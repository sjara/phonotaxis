"""
Clocks, capture-time estimation and latency probes for the video pipeline.

Clock convention
----------------
* ``now_ns()`` (``time.perf_counter_ns``, monotonic) is used for every time
  inside the pipeline and for latency measurements.
* ``time.time()`` (wall clock) is kept for the times already saved in session
  files (controller events, ``/videoTracking/timestamps``) so that existing
  data keeps its meaning.

Capture time
------------
Every frame gets one ``t_capture_ns`` on the ``now_ns`` clock plus a
``CaptureClock`` code saying where it came from:

* ``CAMERA``  -- the camera's hardware timestamp, mapped to the host clock by a
  ``ClockMapper``.
* ``HOST``    -- the host time when ``read()`` returned, minus a per-camera
  latency offset (``config.CAMERA_LATENCY_OFFSET_MS``, default 0).  Used for
  cameras without hardware timestamps, and as a fallback when the hardware
  timestamps turn out to be invalid.
* ``FILE``    -- a synthetic, deterministic clock for video files
  (frame number / fps).
* ``SIDECAR`` -- the original capture time read back from a recording's
  sidecar file (replay).
"""

import threading
import time
import warnings
from collections import OrderedDict, deque
from enum import IntEnum
from typing import Dict, List, Optional, Tuple

import numpy as np


def now_ns() -> int:
    """Monotonic host time in nanoseconds (``time.perf_counter_ns``)."""
    return time.perf_counter_ns()


class CaptureClock(IntEnum):
    """Source of a frame's ``t_capture_ns``.  Saved as an integer."""
    CAMERA = 0
    HOST = 1
    FILE = 2
    SIDECAR = 3


def camera_latency_offset_ns() -> int:
    """``config.CAMERA_LATENCY_OFFSET_MS`` in ns (0 if not configured)."""
    try:
        from phonotaxis import config  # noqa: WPS433 (optional, rig-specific)
        ms = getattr(config, 'CAMERA_LATENCY_OFFSET_MS', 0.0)
    except Exception:
        ms = 0.0
    return int(round(float(ms) * 1e6))


class ClockMapper:
    """
    Map a camera clock to the host ``now_ns`` clock.

    For each frame the observed ``arrival - hw`` equals the true clock offset
    plus the (variable, always positive) transfer delay.  The minimum over a
    sliding window is therefore the offset plus the *minimum* transfer delay,
    which is constant, and it follows slow drift between the two clocks.  The
    remaining fixed bias (exposure-to-timestamp and minimum transfer time) is
    calibrated per rig with the LED test and applied separately.

    The window minimum is maintained with a monotonic deque (O(1) amortized).
    """

    def __init__(self, window_ns: int = 2_000_000_000):
        self.window_ns = int(window_ns)
        self._window: deque = deque()   # (arrival_ns, diff_ns), diffs increasing
        self.offset_ns: Optional[int] = None

    def reset(self) -> None:
        self._window.clear()
        self.offset_ns = None

    def update(self, arrival_ns: int, hw_ns: int) -> int:
        """Add one observation and return the mapped capture time ``hw + offset``."""
        diff = arrival_ns - hw_ns
        win = self._window
        while win and win[-1][1] >= diff:
            win.pop()
        win.append((arrival_ns, diff))
        cutoff = arrival_ns - self.window_ns
        while win[0][0] < cutoff:
            win.popleft()
        self.offset_ns = win[0][1]
        return hw_ns + self.offset_ns


class CaptureTimer:
    """
    Assign ``t_capture_ns`` and its ``CaptureClock`` to each frame of one source.

    Hardware timestamps are validated frame by frame, not trusted: a value that
    is missing, zero, not increasing, or that jumps by more than
    ``max_jump_ns`` beyond the host-clock interval switches that frame to
    ``HOST``.  The first switch prints one warning; every switch is counted in
    ``invalid_hw_count``.  When valid timestamps come back the mapper restarts,
    so a camera-clock reset does not corrupt the offset.
    """

    def __init__(self, host_offset_ns: Optional[int] = None,
                 window_ns: int = 2_000_000_000,
                 max_jump_ns: int = 1_000_000_000,
                 name: str = 'capture'):
        self.host_offset_ns = camera_latency_offset_ns() if host_offset_ns is None else int(host_offset_ns)
        self.mapper = ClockMapper(window_ns)
        self.max_jump_ns = int(max_jump_ns)
        self.name = name
        self.invalid_hw_count = 0
        self._last_hw: Optional[int] = None
        self._last_arrival: Optional[int] = None
        self._warned = False

    def _hw_valid(self, hw: Optional[int], arrival: int) -> bool:
        if hw is None or hw <= 0:
            return False
        if self._last_hw is None:
            return True
        dhw = hw - self._last_hw
        if dhw <= 0:
            return False
        darr = arrival - self._last_arrival
        return dhw <= max(darr, 0) + self.max_jump_ns

    def stamp(self, arrival_ns: int, hw_ns: Optional[int],
              expect_hw: bool = False) -> Tuple[int, CaptureClock]:
        """
        Return ``(t_capture_ns, CaptureClock)`` for one frame.

        Args:
            arrival_ns: host ``now_ns`` when the frame was returned by the source.
            hw_ns: camera timestamp in ns, or None.
            expect_hw: True if the source claims hardware timestamps; a missing
                value is then counted as invalid instead of silently using HOST.
        """
        if hw_ns is not None or expect_hw:
            if self._hw_valid(hw_ns, arrival_ns):
                if self._last_hw is None:
                    self.mapper.reset()
                self._last_hw = hw_ns
                self._last_arrival = arrival_ns
                return self.mapper.update(arrival_ns, hw_ns), CaptureClock.CAMERA
            self.invalid_hw_count += 1
            if not self._warned:
                self._warned = True
                warnings.warn(
                    f"[{self.name}] camera hardware timestamp invalid ({hw_ns!r}); "
                    f"using host arrival time for affected frames. Check the camera's "
                    f"timestamp/chunk-data settings.", RuntimeWarning, stacklevel=2)
            # Restart the mapping when valid timestamps return.
            self._last_hw = None
            self._last_arrival = None
        return arrival_ns - self.host_offset_ns, CaptureClock.HOST


class FileClock:
    """Deterministic synthetic capture clock for video files: ``t0 + n / fps``."""

    def __init__(self, fps: float, t0_ns: Optional[int] = None):
        self.fps = fps if fps and fps > 0 else 30.0
        self.t0_ns = now_ns() if t0_ns is None else int(t0_ns)

    def stamp(self, n: int) -> Tuple[int, CaptureClock]:
        return self.t0_ns + int(round(n * 1e9 / self.fps)), CaptureClock.FILE


# ---------------------------------------------------------------------------
# Latency probes
# ---------------------------------------------------------------------------

class LatencyProbes:
    """
    Bounded, thread-safe record of ``(probe name, frame_id, now_ns)`` stamps.

    Disabled by default; when disabled ``stamp`` is a single attribute check.
    Probes downstream of the GUI (state machine, sound) do not know which frame
    caused them.  ``set_context`` stores the frame being handled on the
    current thread so that those probes can attribute their stamp to it
    (today the slot → state machine → sound chain runs synchronously on the GUI
    thread).  ``register_timestamp`` maps a ``WorkerResult.timestamp`` to its
    frame_id for code that only receives the timestamp (``frame_processed``).
    """

    def __init__(self, capacity: int = 200_000):
        self.enabled = False
        self.capacity = capacity
        self._lock = threading.Lock()
        self._names: Dict[str, int] = {}
        self._rows = np.zeros((capacity, 3), dtype=np.int64)
        self._n = 0
        self._ts_map: 'OrderedDict[float, int]' = OrderedDict()
        self._local = threading.local()

    def enable(self, capacity: Optional[int] = None) -> None:
        if capacity is not None and capacity != self.capacity:
            self.capacity = capacity
            self._rows = np.zeros((capacity, 3), dtype=np.int64)
        self.clear()
        self.enabled = True

    def disable(self) -> None:
        self.enabled = False

    def clear(self) -> None:
        with self._lock:
            self._n = 0
            self._names.clear()
            self._ts_map.clear()

    def stamp(self, name: str, frame_id: Optional[int] = None, t_ns: Optional[int] = None) -> None:
        if not self.enabled:
            return
        if frame_id is None:
            frame_id = getattr(self._local, 'frame_id', -1)
            if frame_id is None:
                frame_id = -1
        t = now_ns() if t_ns is None else t_ns
        with self._lock:
            code = self._names.setdefault(name, len(self._names))
            i = self._n % self.capacity
            self._rows[i, 0] = code
            self._rows[i, 1] = frame_id
            self._rows[i, 2] = t
            self._n += 1

    def set_context(self, frame_id: Optional[int]) -> None:
        if self.enabled:
            self._local.frame_id = frame_id

    def register_timestamp(self, timestamp: float, frame_id: Optional[int], maxlen: int = 4096) -> None:
        if not self.enabled or frame_id is None:
            return
        with self._lock:
            self._ts_map[timestamp] = frame_id
            while len(self._ts_map) > maxlen:
                self._ts_map.popitem(last=False)

    def frame_for_timestamp(self, timestamp: float) -> Optional[int]:
        if not self.enabled:
            return None
        with self._lock:
            return self._ts_map.get(timestamp)

    @property
    def overflowed(self) -> bool:
        return self._n > self.capacity

    def snapshot(self) -> Dict[str, Dict[int, int]]:
        """Return ``{probe name: {frame_id: first t_ns}}`` for the stored stamps."""
        with self._lock:
            n = min(self._n, self.capacity)
            if self._n > self.capacity:
                start = self._n % self.capacity
                rows = np.concatenate([self._rows[start:], self._rows[:start]])
            else:
                rows = self._rows[:n].copy()
            names = {v: k for k, v in self._names.items()}
        out: Dict[str, Dict[int, int]] = {name: {} for name in names.values()}
        for code, fid, t in rows:
            d = out[names[int(code)]]
            d.setdefault(int(fid), int(t))
        return out

    def hops(self, chain: List[str]) -> Dict[str, np.ndarray]:
        """
        Latency in ms between consecutive probes of *chain*, for every frame_id
        that has a stamp at both ends of the hop.
        """
        snap = self.snapshot()
        out = {}
        for a, b in zip(chain[:-1], chain[1:]):
            da, db = snap.get(a, {}), snap.get(b, {})
            common = [f for f in db if f in da and f >= 0]
            out[f'{a}->{b}'] = np.array([(db[f] - da[f]) / 1e6 for f in common])
        return out


#: Process-wide probe registry.  ``probes.enable()`` to start recording.
probes = LatencyProbes()


def summarize_ms(values: np.ndarray) -> Dict[str, float]:
    """mean / p50 / p95 / p99 / max of an array of ms values (NaN if empty)."""
    if values is None or len(values) == 0:
        return {k: float('nan') for k in ('n', 'mean', 'p50', 'p95', 'p99', 'max')}
    v = np.asarray(values, dtype=float)
    return {
        'n': float(len(v)),
        'mean': float(v.mean()),
        'p50': float(np.percentile(v, 50)),
        'p95': float(np.percentile(v, 95)),
        'p99': float(np.percentile(v, 99)),
        'max': float(v.max()),
    }
