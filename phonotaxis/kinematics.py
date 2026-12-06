"""
Kinematics: tracker output -> ``Observation`` (velocity, heading, angular velocity).

Task-agnostic and shared by every paradigm (extracted from the per-paradigm
copies in ``ptparadigms``, without their task rules).  The numeric core is
compiled with Numba (``nogil=True``) when Numba is installed and runs as
plain Python otherwise; both give the same numbers.

Time base (``dt_mode``):

* ``'timestamp'`` (default): differences of the frames' capture times
  (``t_capture_ns``), i.e. the measured frame interval.  Correct when frames
  are skipped or dropped and when the interval fluctuates (FLIR cameras).
* ``'nominal'``: ``frame_id`` differences x 1/fps.  Only for a camera shown to
  have a fixed frame interval; it is wrong for cameras whose interval
  fluctuates.

Velocity and angular velocity are differences over the time since the last
*tracked* sample, so they stay correct across frames where nothing was
tracked.
"""

import math
from typing import Optional

import numpy as np

from .pipeline import FramePacket, Module, Observation

try:
    from numba import njit
    NUMBA_AVAILABLE = True
except ImportError:  # pragma: no cover - depends on the environment
    NUMBA_AVAILABLE = False

    def njit(*args, **kwargs):
        if len(args) == 1 and callable(args[0]):
            return args[0]
        return lambda f: f


MIN_DT = 1e-4  # s; differences shorter than this (duplicate timestamps) give no velocity


@njit(nogil=True, cache=False)
def kinematics_core(x, y, t, orientation,
                    prev_x, prev_y, prev_t, prev_heading, prev_orientation,
                    hist_x, hist_y, hist_cos, hist_sin, hist_vel, hist_omega,
                    hist_ptr, hist_count, smoothing_window):
    """
    One sample of the kinematics.

    Positions and orientation are smoothed with a moving average over
    ``smoothing_window`` tracked samples (orientation as an axial angle, via
    cos/sin of 2θ).  Velocity is the distance between consecutive smoothed
    positions divided by the time between them, heading the direction of that
    displacement (kept when the step is < 0.1 px), angular velocity the
    absolute change of smoothed orientation (wrapped to ±π/2) divided by the
    time.  Velocity and angular velocity are then smoothed over the same
    window.  The history arrays are updated in place.

    Untracked samples (x < 0 or y < 0) change nothing and return zeros.

    Returns (velocity, heading, angular_velocity, dt, new_prev_x, new_prev_y,
    new_prev_t, new_prev_orientation, hist_ptr, hist_count); ``dt`` is -1 if
    there was no previous tracked sample.
    """
    if x < 0.0 or y < 0.0:
        return (0.0, prev_heading, 0.0, -1.0, prev_x, prev_y, prev_t, prev_orientation,
                hist_ptr, hist_count)

    if smoothing_window > 1:
        idx = hist_ptr % smoothing_window
        hist_x[idx] = x
        hist_y[idx] = y
        hist_cos[idx] = np.cos(2.0 * orientation)
        hist_sin[idx] = np.sin(2.0 * orientation)
        hist_ptr += 1
        if hist_count < smoothing_window:
            hist_count += 1
        n = hist_count
        sx = 0.0
        sy = 0.0
        sc = 0.0
        ss = 0.0
        for i in range(n):
            sx += hist_x[i]
            sy += hist_y[i]
            sc += hist_cos[i]
            ss += hist_sin[i]
        smooth_x = sx / n
        smooth_y = sy / n
        smooth_o = np.arctan2(ss / n, sc / n) / 2.0
    else:
        smooth_x = x
        smooth_y = y
        smooth_o = orientation

    raw_vel = 0.0
    raw_omega = 0.0
    heading = prev_heading
    dt = -1.0
    if prev_x >= 0.0 and prev_y >= 0.0:
        dt = t - prev_t
        if dt > MIN_DT:
            dx = smooth_x - prev_x
            dy = smooth_y - prev_y
            dist = np.sqrt(dx * dx + dy * dy)
            raw_vel = dist / dt
            if dist > 0.1:
                heading = np.arctan2(dy, dx)
            d_o = smooth_o - prev_orientation
            d_o = (d_o + np.pi / 2.0) % np.pi - np.pi / 2.0
            raw_omega = abs(d_o) / dt

    if smoothing_window > 1:
        vi = (hist_ptr - 1) % smoothing_window
        hist_vel[vi] = raw_vel
        hist_omega[vi] = raw_omega
        n = hist_count
        sv = 0.0
        so = 0.0
        for i in range(n):
            sv += hist_vel[i]
            so += hist_omega[i]
        velocity = sv / n
        omega = so / n
    else:
        velocity = raw_vel
        omega = raw_omega

    return (velocity, heading, omega, dt, smooth_x, smooth_y, t, smooth_o, hist_ptr, hist_count)


class KinematicsState:
    """Kinematic history of one tracked object (reset per trial if wanted)."""

    def __init__(self, smoothing_window: int = 10):
        self.smoothing_window = max(1, int(smoothing_window))
        n = self.smoothing_window
        self.hist = tuple(np.zeros(n, dtype=np.float64) for _ in range(6))
        self.reset()

    def reset(self):
        for a in self.hist:
            a.fill(0.0)
        self.hist_ptr = 0
        self.hist_count = 0
        self.prev_x = -1.0
        self.prev_y = -1.0
        self.prev_t = 0.0
        self.prev_heading = 0.0
        self.prev_orientation = 0.0

    def step(self, x: float, y: float, t: float, orientation: float):
        """Returns (velocity, heading, angular_velocity, dt or NaN)."""
        (v, h, w, dt, self.prev_x, self.prev_y, self.prev_t, self.prev_orientation,
         self.hist_ptr, self.hist_count) = kinematics_core(
            float(x), float(y), float(t), float(orientation),
            self.prev_x, self.prev_y, self.prev_t, self.prev_heading, self.prev_orientation,
            *self.hist, self.hist_ptr, self.hist_count, self.smoothing_window)
        self.prev_heading = h
        return v, h, w, (dt if dt >= 0.0 else math.nan)


class Kinematics(Module):
    """
    Inline module: tracker output -> ``Observation``.

    Args:
        source: name of the tracker module whose output is read (its
            ``points``, ``orientations`` and ``area``).
        smoothing_window: moving-average window in tracked samples.
        dt_mode: ``'timestamp'`` (default) or ``'nominal'`` (see module doc).
        fps: frame rate for ``'nominal'``; defaults to the chain's fps.

    Parameters (``update``): ``smoothing_window``, ``dt_mode``, ``fps`` and
    ``reset=True`` (clear the history, e.g. at a trial start).
    """

    DT_MODES = ('timestamp', 'nominal')

    def __init__(self, source: str = 'contour_tracker', smoothing_window: int = 10,
                 dt_mode: str = 'timestamp', fps: Optional[float] = None, name: str = 'kinematics'):
        if dt_mode not in self.DT_MODES:
            raise ValueError(f"dt_mode must be one of {self.DT_MODES}")
        self.name = name
        self.source = source
        self.dt_mode = dt_mode
        self.fps = fps
        self.state = KinematicsState(smoothing_window)
        self.resets = 0
        self.warmup()

    @property
    def smoothing_window(self) -> int:
        return self.state.smoothing_window

    def warmup(self):
        """Compile the Numba core now, not on the first frame."""
        if NUMBA_AVAILABLE:
            s = KinematicsState(self.smoothing_window)
            s.step(1.0, 1.0, 0.0, 0.0)
            s.step(2.0, 1.0, 0.01, 0.0)

    def update(self, **params):
        for k, v in params.items():
            if k == 'reset':
                if v:
                    self.state.reset()
                    self.resets += 1
            elif k == 'smoothing_window':
                if int(v) != self.state.smoothing_window:
                    self.state = KinematicsState(int(v))
            elif k == 'dt_mode':
                if v not in self.DT_MODES:
                    raise ValueError(f"dt_mode must be one of {self.DT_MODES}")
                if v != self.dt_mode:
                    self.dt_mode = v
                    self.state.reset()
            elif k == 'fps':
                self.fps = v
            else:
                raise ValueError(f"Kinematics has no parameter '{k}'")

    def time_of(self, frame_id: int, t_capture_ns: int, chain_fps: Optional[float] = None) -> float:
        """Time (s) of a frame on the configured time base."""
        if self.dt_mode == 'timestamp':
            return t_capture_ns * 1e-9
        fps = self.fps or chain_fps
        if not fps:
            raise ValueError("Kinematics dt_mode='nominal' needs fps")
        return frame_id / fps

    def observe(self, frame_id: int, t_capture_ns: int, x: float, y: float,
                orientation: float = 0.0, area: float = 0.0, t_capture_source: int = -1,
                chain_fps: Optional[float] = None, wall_time: float = math.nan) -> Observation:
        """Compute one ``Observation`` from a centroid (x, y < 0: nothing tracked)."""
        valid = x >= 0 and y >= 0
        t = self.time_of(frame_id, t_capture_ns, chain_fps)
        v, h, w, dt = self.state.step(x, y, t, orientation)
        return Observation(frame_id, t_capture_ns, t_capture_source,
                           float(x) if valid else -1.0, float(y) if valid else -1.0,
                           float(orientation), float(area) if valid else 0.0,
                           float(v), float(h), float(w), float(dt), bool(valid), float(wall_time))

    def step(self, packet: FramePacket) -> Observation:
        out = packet.get(self.source) or {}
        pts = out.get('points') or ()
        x, y = pts[0] if pts else (-1, -1)
        o = out.get('orientations') or (0.0,)
        f = packet.frame
        chain_fps = getattr(packet.chain, 'fps', None)
        return self.observe(f.frame_id, f.t_capture_ns, x, y, o[0] if o else 0.0,
                            out.get('area', 0.0), f.t_capture_source, chain_fps, f.wall_time)

    def log_fields(self, obs: Observation):
        return {'velocity': obs.velocity, 'heading': obs.heading,
                'angular_velocity': obs.angular_velocity, 'valid': obs.valid}
