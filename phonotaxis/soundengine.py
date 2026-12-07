"""
Streaming sound engine: one persistent output stream for triggered and steered sounds.

``StreamingSoundPlayer`` opens a single audio output stream at session start
and keeps it running.  The audio driver calls ``_callback`` once per block (for
example every 256 samples); on each block the callback

1. starts any sounds requested since the last block with ``play``/``trigger``
   (preloaded waveforms; no stream is opened per sound) and mixes all sounds
   that are playing;
2. reads the steering ``LatestValue`` (written by video processing, e.g. the
   animal's azimuth) and renders the steered sound, ramping its parameters
   across the block so changes make no clicks.  A value older than
   ``max_age_s`` fades the steered sound out; when values come back it fades
   in again;
3. appends one row to a bounded log: block number, estimated DAC time of the
   block, the frame_id/age of the steering value used and the sounds started.
   Joined with the video frame log on frame_id this gives capture -> DAC
   latency for every block.

It has the same public API as ``SoundPlayer`` (``set_sound``, ``play``,
``stop``, ``connect_state_machine``, ``close``), so a paradigm switches by
changing one line.

The callback only slices, multiplies and adds NumPy arrays into preallocated
buffers.  Do not print, allocate large arrays or take locks in it.
"""

import collections
import math
import threading
import time
from typing import Any, Callable, Dict, Optional, Sequence

import numpy as np

from .latest import LatestValue

LOG_DTYPE = np.dtype([
    ('block', np.int64),
    ('t_callback_ns', np.int64),   # perf_counter when the callback ran
    ('dac_ns', np.int64),          # estimated time the block's first sample reaches the DAC
    ('frame_id', np.int64),        # frame of the steering value used (-1 if none)
    ('value_seq', np.int64),       # LatestValue sequence number used (0 if none)
    ('value_age_ns', np.int64),    # age of that value at callback time (-1 if none)
    ('steer_gain', np.float32),    # steered-sound gain at the end of the block
    ('n_started', np.int32),       # sounds started in this block
    ('first_sound_id', np.int32),  # id of the first sound started (0 if none)
    ('first_request_ns', np.int64),  # when that sound was requested (play() call)
    ('underflow', np.bool_),
])


def _now_ns() -> int:
    return time.perf_counter_ns()


# ---------------------------------------------------------------------------
# Steered sounds
# ---------------------------------------------------------------------------

class SteeredSound:
    """
    Interface for a sound whose parameters follow a ``LatestValue``.

    Parameters are a small float vector (``PARAMS`` names its entries).
    ``render`` *adds* one block into ``out`` while ramping linearly from ``p0``
    to ``p1``, and must keep its own state (e.g. phase) continuous across
    blocks.  Index 0 of the parameter vector must be the gain, so the engine
    can fade the sound in and out.
    """

    PARAMS: Sequence[str] = ('gain',)

    def prepare(self, samplerate: float, nchannels: int, max_frames: int) -> None:
        raise NotImplementedError

    def to_params(self, value: Any) -> np.ndarray:
        """Convert a published value (dict or sequence) to a parameter vector."""
        raise NotImplementedError

    def render(self, out: np.ndarray, p0: np.ndarray, p1: np.ndarray) -> None:
        raise NotImplementedError


class PannedTone(SteeredSound):
    """
    A pure tone with equal-power panning between two output channels.

    Parameters (keys of the published dict):
        gain:    amplitude, 0..1
        azimuth: -1 (all left) .. 0 (centre) .. +1 (all right)
        freq:    frequency in Hz

    Missing keys keep the defaults given here.
    """

    PARAMS = ('gain', 'azimuth', 'freq')

    def __init__(self, freq: float = 4000.0, gain: float = 0.5, azimuth: float = 0.0,
                 left: int = 0, right: int = 1):
        self.defaults = np.array([gain, azimuth, freq], dtype=np.float64)
        self.left, self.right = left, right
        self.phase = 0.0

    def prepare(self, samplerate, nchannels, max_frames):
        self.sr = float(samplerate)
        if max(self.left, self.right) >= nchannels:
            raise ValueError(f"PannedTone channels {self.left},{self.right} need {max(self.left, self.right) + 1} "
                             f"output channels (stream has {nchannels})")
        self._k = np.arange(1, max_frames + 1, dtype=np.float64)
        self._r = np.empty(max_frames)
        self._a = np.empty(max_frames)
        self._b = np.empty(max_frames)
        self._s = np.empty(max_frames)
        self.phase = 0.0

    def to_params(self, value):
        p = self.defaults.copy()
        if isinstance(value, dict):
            for i, name in enumerate(self.PARAMS):
                if name in value:
                    p[i] = float(value[name])
        elif value is not None:
            v = np.asarray(value, dtype=np.float64).ravel()
            p[:len(v)] = v[:len(p)]
        p[0] = min(max(p[0], 0.0), 1.0)
        p[1] = min(max(p[1], -1.0), 1.0)
        p[2] = min(max(p[2], 0.0), self.sr / 2 if hasattr(self, 'sr') else p[2])
        return p

    def render(self, out, p0, p1):
        n = out.shape[0]
        r = np.multiply(self._k[:n], 1.0 / n, out=self._r[:n])       # (1..n)/n: ends exactly at p1
        # phase increment ramps with frequency
        inc = np.multiply(r, (p1[2] - p0[2]), out=self._a[:n])
        inc += p0[2]
        inc *= 2.0 * math.pi / self.sr
        phase = np.cumsum(inc, out=self._b[:n])
        phase += self.phase
        self.phase = float(phase[-1] % (2.0 * math.pi))
        s = np.sin(phase, out=self._s[:n])
        # gain and azimuth ramps -> equal-power left/right gains
        g = np.multiply(r, (p1[0] - p0[0]), out=self._a[:n])
        g += p0[0]
        az = np.multiply(r, (p1[1] - p0[1]), out=self._b[:n])
        az += p0[1]
        az += 1.0
        az *= math.pi / 4.0                       # 0 .. pi/2
        s *= g                                    # s = gain * sin
        out[:, self.left] += s * np.cos(az)
        out[:, self.right] += s * np.sin(az)


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------

def _default_stream_factory(**kwargs):
    import sounddevice as sd
    return sd.OutputStream(**kwargs)


class NullOutputStream:
    """
    A silent stand-in for ``sounddevice.OutputStream`` (no sound card needed).

    A thread calls the audio callback once per block, paced in real time, and
    reports a fixed output latency (``latency_s``) in ``time_info``, so the
    engine runs, steers and logs exactly as with a sound card.  The output is
    discarded; ``levels`` holds the peak of each channel in the last block
    (for displays).  Use it with ``StreamingSoundPlayer(stream_factory=
    NullOutputStream)`` or ``soundmodule.create_player(backend='null')``.
    """

    def __init__(self, samplerate=44100, blocksize=256, channels=2, callback=None,
                 latency_s: float = 0.005, **_ignored):
        self.samplerate = float(samplerate)
        self.blocksize = int(blocksize) or 256
        self.channels = int(channels)
        self.callback = callback
        self.latency_s = latency_s if isinstance(latency_s, float) else 0.005
        self.levels = np.zeros(self.channels)
        self.blocks = 0
        self._run = False
        self._thread = None

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._run = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name='null-audio')
        self._thread.start()

    def _loop(self):
        from types import SimpleNamespace
        buf = np.zeros((self.blocksize, self.channels), dtype=np.float32)
        status = SimpleNamespace(output_underflow=False)
        period = self.blocksize / self.samplerate
        t_next = time.perf_counter()
        while self._run:
            t_next += period
            delay = t_next - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            else:
                t_next = time.perf_counter()           # fell behind: no catch-up burst
            now = time.perf_counter()
            info = SimpleNamespace(currentTime=now, outputBufferDacTime=now + self.latency_s)
            self.callback(buf, self.blocksize, info, status)
            self.levels = np.abs(buf).max(axis=0)
            self.blocks += 1

    def stop(self):
        self._run = False
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def close(self):
        self.stop()


class StreamingSoundPlayer:
    """
    Persistent-stream sound player with triggered and steered sounds.

    Args:
        samplerate: Stream sample rate (Hz). Every sound must use the same rate.
        device: Output device (sounddevice id or name, e.g. ``'hw:2,0'``).
        blocksize: Samples per audio block (smaller = lower latency, more CPU).
        nchannels: Output channels.
        latency: Passed to the stream (``'low'``, ``'high'`` or seconds).
        steering: The ``LatestValue`` to follow. Created if not given.
        steered_sound: A ``SteeredSound`` (e.g. ``PannedTone``), or None for
            triggered sounds only.
        max_age_s: Steering values older than this fade the steered sound out.
        ramp_blocks: Blocks over which the steered sound fades in/out when it
            is switched on/off or the value goes stale.
        stream_factory: Called with the stream's keyword arguments; defaults to
            ``sounddevice.OutputStream``. Tests pass a fake.
        log_capacity: Blocks kept in the log ring.
        autostart: Open and start the stream immediately.
    """

    def __init__(self, samplerate: int = 44100, device=None, blocksize: int = 256,
                 nchannels: int = 2, latency='low',
                 steering: Optional[LatestValue] = None,
                 steered_sound: Optional[SteeredSound] = None,
                 max_age_s: float = 0.1, ramp_blocks: int = 4,
                 stream_factory: Optional[Callable] = None,
                 log_capacity: int = 200_000, autostart: bool = True):
        self.samplerate = int(samplerate)
        self.device = device
        self.blocksize = int(blocksize)
        self.nchannels = int(nchannels)
        self.latency = latency
        self.steering = steering if steering is not None else LatestValue()
        self.steered_sound = steered_sound
        self.max_age_ns = int(max_age_s * 1e9)
        self.ramp_blocks = max(1, int(ramp_blocks))
        self._stream_factory = stream_factory or _default_stream_factory

        self.sounds: Dict[int, np.ndarray] = {}
        self._commands = collections.deque()     # ('play', id, t_ns) / ('stop',)
        self._voices = []                         # [wave, pos, id]
        self._steer_enabled = steered_sound is not None
        self._fade = 0.0                          # 0..1 fade of the steered sound
        self._p_prev: Optional[np.ndarray] = None
        self._done = threading.Event()
        self._done.set()

        max_frames = max(self.blocksize, 1) * 8   # tolerate drivers that vary the block size
        self._max_frames = max_frames
        if steered_sound is not None:
            steered_sound.prepare(self.samplerate, self.nchannels, max_frames)

        self.block_count = 0
        self.underflow_count = 0
        self._log = np.zeros(log_capacity, dtype=LOG_DTYPE)
        self._log_capacity = log_capacity

        self.stream = None
        if autostart:
            self.start()

    # -- stream control ---------------------------------------------------

    def start(self):
        """Open (if needed) and start the persistent output stream."""
        if self.stream is None:
            kwargs = dict(samplerate=self.samplerate, blocksize=self.blocksize,
                          channels=self.nchannels, dtype='float32', latency=self.latency,
                          callback=self._callback)
            if self.device is not None:
                kwargs['device'] = self.device
            self.stream = self._stream_factory(**kwargs)
        self.stream.start()

    def close(self):
        """Stop all sounds and close the stream."""
        self.stop()
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            finally:
                self.stream = None
        self.sounds.clear()

    # -- SoundPlayer-compatible API -----------------------------------------

    def set_sound(self, sound_id: int, sound) -> None:
        """Preload a ``Sound`` (or an array of shape (n,) / (n, channels)) under an id."""
        wave = getattr(sound, 'wave', sound)
        srate = getattr(sound, 'srate', self.samplerate)
        if int(srate) != self.samplerate:
            raise ValueError(f"Sound {sound_id} has srate {srate}; the stream runs at {self.samplerate} Hz")
        wave = np.asarray(wave, dtype=np.float32)
        if wave.ndim == 1:
            wave = wave[:, None]
        if wave.shape[1] != self.nchannels:
            if wave.shape[1] == 1:
                wave = np.repeat(wave, self.nchannels, axis=1)
            else:
                fixed = np.zeros((wave.shape[0], self.nchannels), np.float32)
                c = min(self.nchannels, wave.shape[1])
                fixed[:, :c] = wave[:, :c]
                wave = fixed
        self.sounds[sound_id] = np.ascontiguousarray(wave)

    def play(self, sound_id: int) -> None:
        """
        Same codes as ``SoundPlayer.play``: 0 no action, positive plays that
        sound (mixed with any playing), -1 stops all triggered sounds.

        Thread-safe and non-blocking: the sound starts at the next audio block.
        """
        if sound_id == 0:
            return
        if sound_id == -1:
            self.stop()
            return
        if sound_id > 0:
            if sound_id not in self.sounds:
                print(f"Warning: Sound ID {sound_id} not found")
                return
            self._commands.append(('play', sound_id, _now_ns()))
            self._done.clear()   # after appending: an idle callback can't set it before the sound starts
        else:
            print(f"Warning: Unrecognized control signal {sound_id} (reserved for future use)")

    trigger = play

    def stop(self) -> None:
        """Stop all triggered sounds at the next block (the steered sound is unaffected)."""
        self._commands.append(('stop',))

    def wait_until_done(self, timeout: Optional[float] = None) -> bool:
        """Wait until no triggered sound is playing."""
        return self._done.wait(timeout)

    def connect_state_machine(self, state_machine, steering_on: Optional[int] = None,
                              steering_off: Optional[int] = None) -> None:
        """
        Play the state machine's integer outputs (``integerOutput``).

        ``steering_on`` / ``steering_off``: integer output codes that switch the
        steered sound on / off instead of playing a sound (e.g. 100 and 101 in
        the state matrix's ``integerOut``).  The connection is direct: with a
        threaded controller the call runs on the control thread and never
        waits for the GUI.
        """
        self._steering_codes = {}
        if steering_on is not None:
            self._steering_codes[int(steering_on)] = True
        if steering_off is not None:
            self._steering_codes[int(steering_off)] = False
        state_machine.integerOutput.connect(self._on_integer_output if self._steering_codes else self.play)

    def _on_integer_output(self, code: int) -> None:
        codes = getattr(self, '_steering_codes', {})
        if code in codes:
            self.set_steering_enabled(codes[code])
        else:
            self.play(code)

    # -- steering -------------------------------------------------------------

    def set_steering_enabled(self, enabled: bool) -> None:
        """Switch the steered sound on or off (it fades over ``ramp_blocks``)."""
        self._steer_enabled = bool(enabled) and self.steered_sound is not None

    @property
    def steering_enabled(self) -> bool:
        return self._steer_enabled

    # -- log ------------------------------------------------------------------

    def append_to_file(self, h5file, group: str = 'soundLog') -> None:
        """
        Save the per-block log (``LOG_DTYPE`` columns) as datasets of *group*.

        Its ``frame_id`` column joins with the video frame log
        (``/videoTracking/frameLog``): together they give the capture -> DAC
        latency of every block (``capture_to_dac_ms``).
        """
        log = self.get_log()
        g = h5file.create_group(group)
        for name in log.dtype.names:
            g.create_dataset(name, data=log[name])
        g.attrs['samplerate'] = self.samplerate
        g.attrs['blocksize'] = self.blocksize
        g.attrs['underflow_count'] = self.underflow_count

    def get_log(self) -> np.ndarray:
        """The logged blocks, oldest first (at most ``log_capacity``)."""
        n = self.block_count
        cap = self._log_capacity
        if n <= cap:
            return self._log[:n].copy()
        i = n % cap
        return np.concatenate([self._log[i:], self._log[:i]])

    # -- audio callback ---------------------------------------------------------

    def _callback(self, outdata, frames, time_info, status):
        t_cb = _now_ns()
        row = self._log[self.block_count % self._log_capacity]
        row['block'] = self.block_count
        row['t_callback_ns'] = t_cb
        try:
            dac_delay = time_info.outputBufferDacTime - time_info.currentTime
        except AttributeError:
            dac_delay = 0.0
        row['dac_ns'] = t_cb + int(dac_delay * 1e9) if dac_delay > 0 else t_cb
        underflow = bool(getattr(status, 'output_underflow', False))
        row['underflow'] = underflow
        if underflow:
            self.underflow_count += 1

        outdata.fill(0)

        # 1. commands -> voices
        n_started = 0
        row['first_sound_id'] = 0
        row['first_request_ns'] = 0
        cmds = self._commands
        while cmds:
            cmd = cmds.popleft()
            if cmd[0] == 'stop':
                self._voices.clear()
            else:
                wave = self.sounds.get(cmd[1])
                if wave is not None:
                    self._voices.append([wave, 0, cmd[1]])
                    if n_started == 0:
                        row['first_sound_id'] = cmd[1]
                        row['first_request_ns'] = cmd[2]
                    n_started += 1
        row['n_started'] = n_started

        # mix triggered sounds
        if self._voices:
            keep = []
            for v in self._voices:
                wave, pos = v[0], v[1]
                n = min(frames, wave.shape[0] - pos)
                if n > 0:
                    outdata[:n] += wave[pos:pos + n]
                    v[1] = pos + n
                if v[1] < wave.shape[0]:
                    keep.append(v)
            self._voices = keep
        if not self._voices and not self._commands:
            self._done.set()

        # 2. steered sound
        snd = self.steered_sound
        item = self.steering.read()
        if item is not None:
            row['frame_id'] = -1 if item.frame_id is None else item.frame_id
            row['value_seq'] = item.seq
            age = item.age_ns(t_cb)
            row['value_age_ns'] = age
        else:
            row['frame_id'] = -1
            row['value_seq'] = 0
            row['value_age_ns'] = -1
            age = None
        if snd is not None and frames <= self._max_frames:
            fresh = item is not None and age <= self.max_age_ns
            target_fade = 1.0 if (self._steer_enabled and fresh) else 0.0
            step = 1.0 / self.ramp_blocks
            fade0 = self._fade
            if target_fade > fade0:
                fade1 = min(target_fade, fade0 + step)
            else:
                fade1 = max(target_fade, fade0 - step)
            if fade0 > 0.0 or fade1 > 0.0:
                p1 = snd.to_params(item.value) if item is not None else self._p_prev
                if p1 is None:
                    p1 = snd.to_params(None)
                p0 = self._p_prev if self._p_prev is not None else p1
                q0 = p0.copy()
                q1 = p1.copy()
                q0[0] *= fade0
                q1[0] *= fade1
                snd.render(outdata[:frames], q0, q1)
                self._p_prev = p1
                row['steer_gain'] = q1[0]
            else:
                row['steer_gain'] = 0.0
            self._fade = fade1
        else:
            row['steer_gain'] = 0.0

        np.clip(outdata, -1.0, 1.0, out=outdata)
        self.block_count += 1


def capture_to_dac_ms(log: np.ndarray) -> np.ndarray:
    """
    Per-block latency from the capture of the steering value's frame to the DAC (ms).

    Uses ``value_age_ns`` (age at callback time) plus the callback → DAC delay.
    Blocks without a steering value are excluded.
    """
    ok = log['value_age_ns'] >= 0
    return (log['value_age_ns'][ok] + (log['dac_ns'][ok] - log['t_callback_ns'][ok])) / 1e6


def trigger_to_dac_ms(log: np.ndarray) -> np.ndarray:
    """Latency from ``play()`` to the DAC time of the block where the sound started (ms)."""
    ok = log['n_started'] > 0
    return (log['dac_ns'][ok] - log['first_request_ns'][ok]) / 1e6
