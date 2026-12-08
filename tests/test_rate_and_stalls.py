"""
The rate the camera actually delivers, and nothing slow on the GUI thread.

* A camera can report the rate it was asked for while delivering less (a FLIR
  camera whose exposure time is too long for it): the pipeline must follow
  the measured rate.
* Starting a recording, or playing a sound, must not block the caller (the
  GUI thread), and a busy GUI thread must not leave a queue of stale frames.
"""
import time

import numpy as np
import pytest

from phonotaxis.simsources import SimulatedCamera
from phonotaxis.videomodule import VideoThread
from phonotaxis.videoworkers import FrameRateMeter


def test_frame_rate_meter_uses_the_camera_counter_across_drops():
    meter = FrameRateMeter(window_s=1.0)
    period_ns = 1e9 / 66
    for k in range(200):
        if k % 5 == 0:
            continue                                  # 20% of the frames never arrive
        meter.update(int(k * period_ns), camera_frame_id=k)
    assert meter.fps == pytest.approx(66, rel=0.01)


def test_frame_rate_meter_without_a_counter_counts_frames():
    meter = FrameRateMeter(window_s=0.5)
    assert meter.fps == 0.0
    for k in range(100):
        meter.update(int(k * 1e9 / 50))
    assert meter.fps == pytest.approx(50, rel=0.01)


def _start(qtbot, source, **kw):
    vt = VideoThread(source, tracking=kw.pop('tracking', False), **kw)
    vt.start()
    return vt


def _stop(vt):
    vt.stop()
    vt.wait(3000)


def test_video_thread_follows_the_measured_rate(qtbot, tmp_path):
    cam = SimulatedCamera(fps=66, reported_fps=200)       # asked for 200, delivers 66
    vt = _start(qtbot, cam)
    try:
        with qtbot.waitSignal(vt.fps_measured, timeout=4000) as sig:
            pass
        measured, reported = sig.args
        assert measured == pytest.approx(66, rel=0.05) and reported == 200
        assert vt.fps == pytest.approx(66, rel=0.05)
        assert vt.chain.fps == vt.fps                       # time budget follows
        vt.start_recording(str(tmp_path / 'r.mp4'))
        assert vt.record_worker.fps == pytest.approx(66, rel=0.05)   # not 200
        vt.stop_recording()
    finally:
        _stop(vt)


def test_no_warning_when_the_camera_delivers_what_it_reports(qtbot):
    vt = _start(qtbot, SimulatedCamera(fps=100))
    try:
        qtbot.waitUntil(lambda: vt.capture_worker.measured_fps > 0, timeout=4000)
        qtbot.wait(100)
        assert not vt._fps_warned
        assert vt.fps == pytest.approx(100, rel=0.03)
    finally:
        _stop(vt)


def test_a_busy_gui_thread_gets_the_newest_frame_not_a_backlog(qtbot):
    cam = SimulatedCamera(fps=200)
    vt = _start(qtbot, cam, tracking=True, display_fps=60)
    lags = []

    def slow_slot(timestamp, frame, points, contour):
        lags.append(time.time() - timestamp)
        time.sleep(0.1)                                     # a GUI thread 6x too slow

    vt.frame_processed.connect(slow_slot)
    try:
        qtbot.wait(2000)
    finally:
        _stop(vt)
    assert len(lags) > 8
    # Without the hand-off, 60 signals/s pile up behind a 10/s slot and the
    # lag grows by ~0.8 s every second.
    assert max(lags[3:]) < 0.15


def test_sound_player_play_does_not_block(monkeypatch):
    from phonotaxis import soundmodule
    calls = []

    def slow_play(wave, srate, device=None):
        time.sleep(0.1)                                     # opening a PortAudio stream
        calls.append(len(wave))

    monkeypatch.setattr(soundmodule.sd, 'play', slow_play)
    monkeypatch.setattr(soundmodule.sd, 'stop', lambda: calls.append('stop'))
    player = soundmodule.SoundPlayer()
    player.set_sound(1, type('S', (), {'wave': np.zeros(10), 'srate': 1000})())
    t0 = time.perf_counter()
    for _ in range(5):
        player.play(1)
    assert time.perf_counter() - t0 < 0.02
    deadline = time.time() + 2
    while not calls and time.time() < deadline:
        time.sleep(0.01)
    assert calls and calls[0] == 10
    time.sleep(0.25)
    assert len(calls) <= 2                                  # stale requests are skipped
