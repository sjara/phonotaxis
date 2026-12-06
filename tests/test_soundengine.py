"""Tests for LatestValue and StreamingSoundPlayer (driven by a fake stream)."""
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from phonotaxis.latest import LatestValue
from phonotaxis.soundengine import (PannedTone, StreamingSoundPlayer, capture_to_dac_ms,
                                    trigger_to_dac_ms)

SR = 48000
BLOCK = 256


class FakeStream:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.callback = kwargs['callback']
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    def close(self):
        self.closed = True


def make_player(**kw):
    kw.setdefault('samplerate', SR)
    kw.setdefault('blocksize', BLOCK)
    return StreamingSoundPlayer(stream_factory=FakeStream, **kw)


def run_blocks(player, n, frames=BLOCK, dac_delay=0.005, underflow=False):
    """Call the audio callback n times; return the concatenated output."""
    out = []
    for _ in range(n):
        buf = np.zeros((frames, player.nchannels), np.float32)
        t = SimpleNamespace(currentTime=1.0, outputBufferDacTime=1.0 + dac_delay)
        player._callback(buf, frames, t, SimpleNamespace(output_underflow=underflow))
        out.append(buf)
    return np.concatenate(out)


# ---------------------------------------------------------------------------
# LatestValue
# ---------------------------------------------------------------------------

def test_latest_value_read_write_and_age():
    slot = LatestValue()
    assert slot.read() is None
    t_cap = time.perf_counter_ns() - 3_000_000
    item = slot.write({'a': 1}, frame_id=7, t_capture_ns=t_cap)
    got = slot.read()
    assert got is item and got.seq == 1 and got.frame_id == 7 and got.value == {'a': 1}
    assert 3_000_000 <= got.age_ns() < 1_000_000_000
    slot.write(2)
    assert slot.read().seq == 2 and slot.read().frame_id is None


def test_latest_value_readers_see_consistent_items():
    slot = LatestValue()
    stop = threading.Event()
    bad = []

    def writer():
        i = 0
        while not stop.is_set():
            i += 1
            slot.write(i, frame_id=i, t_capture_ns=i)

    def reader():
        while not stop.is_set():
            it = slot.read()
            if it is not None and not (it.value == it.frame_id == it.t_capture_ns):
                bad.append(it)

    ts = [threading.Thread(target=writer)] + [threading.Thread(target=reader) for _ in range(3)]
    for t in ts:
        t.start()
    time.sleep(0.2)
    stop.set()
    for t in ts:
        t.join()
    assert not bad


# ---------------------------------------------------------------------------
# Stream lifecycle and triggered sounds
# ---------------------------------------------------------------------------

def test_stream_opened_once_with_settings():
    p = make_player(device='hw:9,0', nchannels=2)
    assert p.stream.started
    kw = p.stream.kwargs
    assert kw['samplerate'] == SR and kw['blocksize'] == BLOCK and kw['channels'] == 2
    assert kw['dtype'] == 'float32' and kw['device'] == 'hw:9,0'
    p.close()
    assert p.stream is None


def test_triggered_sound_is_mixed_at_next_block_and_finishes():
    p = make_player()
    wave = np.full((600, 2), 0.25, np.float32)
    p.set_sound(1, wave)
    assert run_blocks(p, 1).max() == 0.0          # nothing requested
    p.play(1)
    assert not p.wait_until_done(0)
    out = run_blocks(p, 4)
    assert np.allclose(out[:600], 0.25) and np.allclose(out[600:], 0.0)
    assert p.wait_until_done(0)
    log = p.get_log()
    assert list(log['n_started']) == [0, 1, 0, 0, 0]
    assert log['first_sound_id'][1] == 1


def test_two_sounds_mix_and_clip():
    p = make_player()
    p.set_sound(1, np.full((BLOCK, 2), 0.7, np.float32))
    p.set_sound(2, np.full((BLOCK, 2), 0.7, np.float32))
    p.play(1)
    p.play(2)
    out = run_blocks(p, 1)
    assert np.allclose(out, 1.0)                   # 1.4 clipped
    assert p.get_log()['n_started'][0] == 2


def test_stop_and_codes():
    p = make_player()
    p.set_sound(1, np.full((10 * BLOCK, 2), 0.5, np.float32))
    p.play(0)                                      # no action
    p.play(1)
    run_blocks(p, 1)
    p.play(-1)                                     # stop all
    assert np.allclose(run_blocks(p, 1), 0.0)


def test_mono_sound_is_spread_to_all_channels_and_srate_checked():
    p = make_player(nchannels=2)
    p.set_sound(3, SimpleNamespace(wave=np.ones(100), srate=SR))
    assert p.sounds[3].shape == (100, 2)
    with pytest.raises(ValueError):
        p.set_sound(4, SimpleNamespace(wave=np.ones(100), srate=44100))


def test_trigger_latency_log():
    p = make_player()
    p.set_sound(1, np.ones((10, 2), np.float32))
    p.play(1)
    time.sleep(0.002)
    run_blocks(p, 1, dac_delay=0.004)
    lat = trigger_to_dac_ms(p.get_log())
    assert len(lat) == 1 and 6.0 <= lat[0] < 100.0   # >= 2 ms wait + 4 ms to the DAC


def test_underflow_counted():
    p = make_player()
    run_blocks(p, 3, underflow=True)
    assert p.underflow_count == 3 and p.get_log()['underflow'].all()


def test_log_ring_wraps():
    p = make_player(log_capacity=5)
    run_blocks(p, 12)
    log = p.get_log()
    assert list(log['block']) == [7, 8, 9, 10, 11]


# ---------------------------------------------------------------------------
# Steered sound
# ---------------------------------------------------------------------------

def steered_player(**kw):
    slot = LatestValue()
    tone = PannedTone(freq=1000.0, gain=0.5)
    p = make_player(steering=slot, steered_sound=tone, ramp_blocks=2, **kw)
    return p, slot


def _fresh(slot, value, frame_id=1):
    slot.write(value, frame_id=frame_id, t_capture_ns=time.perf_counter_ns())


def test_steered_silent_without_value_then_fades_in():
    p, slot = steered_player()
    assert np.allclose(run_blocks(p, 2), 0.0)
    _fresh(slot, {'gain': 0.5, 'azimuth': 0.0})
    out = run_blocks(p, 4)
    g = p.get_log()['steer_gain']
    assert list(np.round(g[2:], 3)) == [0.25, 0.5, 0.5, 0.5]   # 2-block fade-in
    assert np.abs(out).max() > 0.3


def test_panning_equal_power():
    p, slot = steered_player()
    for az, expect in ((-1.0, (1, 0)), (1.0, (0, 1)), (0.0, (0.707, 0.707))):
        _fresh(slot, {'gain': 0.5, 'azimuth': az})
        out = run_blocks(p, 20)[-10 * BLOCK:]
        rms = np.sqrt((out ** 2).mean(axis=0)) / (0.5 / np.sqrt(2))
        assert np.allclose(rms, expect, atol=0.02), (az, rms)


def test_parameter_changes_are_ramped_without_clicks():
    p, slot = steered_player()
    _fresh(slot, {'gain': 0.5, 'azimuth': -1.0, 'freq': 1000.0})
    run_blocks(p, 5)
    _fresh(slot, {'gain': 0.5, 'azimuth': 1.0, 'freq': 2000.0})   # abrupt jump
    out = run_blocks(p, 3)
    # largest sample-to-sample step stays near that of a 2 kHz sine at 0.5 (2*pi*f/sr*A ~ 0.13)
    assert np.abs(np.diff(out, axis=0)).max() < 0.15


def test_stale_value_fades_out_and_returns():
    p, slot = steered_player(max_age_s=0.05)
    slot.write({'gain': 0.5}, frame_id=1, t_capture_ns=time.perf_counter_ns() - 200_000_000)
    assert np.allclose(run_blocks(p, 3), 0.0)          # stale from the start: silent
    _fresh(slot, {'gain': 0.5}, frame_id=2)
    run_blocks(p, 3)
    assert p.get_log()['steer_gain'][-1] == pytest.approx(0.5)
    slot.write({'gain': 0.5}, frame_id=3, t_capture_ns=time.perf_counter_ns() - 200_000_000)
    run_blocks(p, 3)
    assert p.get_log()['steer_gain'][-1] == 0.0          # faded out


def test_steering_switch_off_and_on():
    p, slot = steered_player()
    _fresh(slot, {'gain': 0.5})
    run_blocks(p, 3)
    p.set_steering_enabled(False)
    run_blocks(p, 3)
    assert p.get_log()['steer_gain'][-1] == 0.0
    p.set_steering_enabled(True)
    _fresh(slot, {'gain': 0.5})
    run_blocks(p, 3)
    assert p.get_log()['steer_gain'][-1] == pytest.approx(0.5)


def test_capture_to_dac_log():
    p, slot = steered_player()
    slot.write({'gain': 0.5}, frame_id=42, t_capture_ns=time.perf_counter_ns() - 10_000_000)
    run_blocks(p, 1, dac_delay=0.005)
    log = p.get_log()
    assert log['frame_id'][0] == 42 and log['value_seq'][0] == 1
    lat = capture_to_dac_ms(log)
    assert 15.0 <= lat[0] < 100.0                         # 10 ms old + 5 ms to the DAC


def test_phase_continuous_across_blocks():
    p, slot = steered_player()
    _fresh(slot, {'gain': 0.5, 'azimuth': -1.0, 'freq': 1000.0})
    out = run_blocks(p, 10)[3 * BLOCK:, 0]               # after the fade-in
    expected_step = 2 * np.pi * 1000 / SR * 0.5
    assert np.abs(np.diff(out)).max() <= expected_step * 1.01


def test_state_machine_connection():
    p = make_player()
    sig = SimpleNamespace(connected=[])
    sm = SimpleNamespace(integerOutput=SimpleNamespace(connect=sig.connected.append))
    p.connect_state_machine(sm)
    assert sig.connected == [p.play]
