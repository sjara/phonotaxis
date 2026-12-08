"""
Simulated cameras, for developing and testing without a rig.

``SimulatedCamera`` draws a dark elongated blob (the "animal") on a light
background at a fixed frame rate, paced in real time like a camera.  The
blob either follows a built-in path or the position given by
``set_target`` (e.g. the computer mouse over a ``VideoWidget``).

Like the rig's FLIR camera it reports a hardware timestamp and a frame
counter, on its own clock (a different epoch and a small drift), and the
frame arrives a short random transfer delay after it was "captured".  So
the whole timing path (``ClockMapper``, ``CaptureClock.CAMERA``, camera drop
counting) runs as it does on the rig.  ``clock='host'`` emulates a webcam
instead: no hardware timestamp, no frame counter, and arrival jitter.

If the reader falls more than two frames behind, frames are skipped, as a
camera's buffer would overflow; the frame counter then has a gap, which
``VideoThread.drop_counts()['camera']`` reports.  ``drop_every=N`` skips one
frame in every N on purpose.  ``reported_fps`` makes the camera report a
rate it does not deliver, like a FLIR camera whose exposure time limits it
below the requested rate.

Motion (``motion``):

* ``'figure8'``: a figure eight around the image centre, ``period_s`` per
  loop (speed varies along the path: fast in the middle, slow at the ends);
* ``'circle'``: constant speed on a circle;
* ``'still'``: stays at the centre;
* ``'mouse'``: follows ``set_target((x, y))``; ``set_target(None)`` hides the
  blob (nothing to track).

The blob's long axis follows its direction of motion, so orientation and
angular velocity change on curves.

Open one from a spec string with ``phonotaxis.sources.open_source``
(``'synthetic'``, ``'synthetic:circle'``, ``'mouse'``).
"""

import math
import random
import threading
import time
from typing import Optional, Tuple

import cv2
import numpy as np

from .timing import now_ns
from .videosource import FrameInfo, VideoSource

MOTIONS = ('figure8', 'circle', 'still', 'mouse')


class SimulatedCamera(VideoSource):
    """
    A real-time camera emulator (see module doc).

    Args:
        fps: frame rate.
        size: (width, height) in pixels.
        motion: ``'figure8'``, ``'circle'``, ``'still'`` or ``'mouse'``.
        period_s: time for one loop of the path.
        blob_axes: half-axes of the blob ellipse (px).  The default area
            (about 4400 px²) is above the tracker's default ``minarea`` (4000).
        background, blob_level: grey levels (the tracker's default threshold
            is 128).
        clock: ``'camera'`` (hardware timestamps and frame counter) or
            ``'host'`` (webcam-like: neither).
        transfer_ms: (min, max) random delay from capture to arrival.
        drift_ppm: camera clock rate error.
        drop_every: skip one frame in every N (0: never).
        seed: random seed for the transfer delays.
        reported_fps: what ``fps`` reports, if not the rate delivered (e.g.
            ``SimulatedCamera(fps=66, reported_fps=200)``: asked for 200,
            limited to 66 by the exposure time).
    """

    def __init__(self, fps: float = 210.0, size: Tuple[int, int] = (640, 480),
                 motion: str = 'figure8', period_s: float = 6.0,
                 blob_axes: Tuple[int, int] = (50, 28), background: int = 200,
                 blob_level: int = 30, clock: str = 'camera',
                 transfer_ms: Tuple[float, float] = (0.1, 0.4), drift_ppm: float = 20.0,
                 drop_every: int = 0, seed: Optional[int] = None,
                 reported_fps: Optional[float] = None):
        super().__init__()
        if motion not in MOTIONS:
            raise ValueError(f"motion must be one of {MOTIONS}")
        if clock not in ('camera', 'host'):
            raise ValueError("clock must be 'camera' or 'host'")
        self._fps = float(fps)
        self.reported_fps = reported_fps
        self.width, self.height = int(size[0]), int(size[1])
        self.motion = motion
        self.period_s = float(period_s)
        self.blob_axes = (int(blob_axes[0]), int(blob_axes[1]))
        self.background = int(background)
        self.blob_level = int(blob_level)
        self.clock = clock
        self.provides_hw_timestamps = clock == 'camera'
        self.provides_frame_ids = clock == 'camera'
        self.transfer_ms = transfer_ms
        self.drift = 1.0 + drift_ppm * 1e-6
        self.drop_every = int(drop_every)
        self._rng = random.Random(seed)
        self._target: Optional[Tuple[float, float]] = None
        self._lock = threading.Lock()
        self._opened = False
        self.skipped_frames = 0          # frames skipped because the reader was late

    # -- control -----------------------------------------------------------------

    def set_target(self, pos: Optional[Tuple[float, float]]) -> None:
        """Position of the blob in ``'mouse'`` mode (image coordinates); None hides it."""
        with self._lock:
            self._target = None if pos is None else (float(pos[0]), float(pos[1]))

    # -- VideoSource ---------------------------------------------------------------

    def open(self) -> bool:
        self._t0 = now_ns()
        self._k = 0                                  # index of the next frame
        self._cam_epoch_ns = 5_000_000_000_000       # the camera clock starts elsewhere
        self._prev_pos: Optional[Tuple[float, float]] = None
        self._angle = 0.0
        self._image = np.empty((self.height, self.width), np.uint8)
        self._opened = True
        return True

    def release(self) -> None:
        self._opened = False

    @property
    def fps(self) -> float:
        return self._fps if self.reported_fps is None else float(self.reported_fps)

    def set_fps(self, fps: float) -> bool:
        self._fps = float(fps)
        if self._opened:                              # restart the frame grid at the new rate
            self._t0 = now_ns()
            self._k = 0
        return True

    @property
    def frame_width(self) -> int:
        return self.width

    @property
    def frame_height(self) -> int:
        return self.height

    def read(self):
        info = self.read_frame()
        return info.ok, info.image

    def read_frame(self) -> FrameInfo:
        if not self._opened:
            return FrameInfo(False, None, now_ns())
        period_ns = 1e9 / self._fps
        # Late reader: skip to the newest frame that has been "captured"
        now = now_ns()
        newest = int((now - self._t0) // period_ns)
        if newest - self._k > 2:
            self.skipped_frames += newest - self._k
            self._k = newest
        if self.drop_every and self._k % self.drop_every == self.drop_every - 1:
            self._k += 1
            self.skipped_frames += 1
        k = self._k
        self._k += 1

        t_capture = self._t0 + int(k * period_ns)
        lo, hi = self.transfer_ms
        if self.clock == 'host':
            lo, hi = lo, hi + 2.0                     # USB webcams: more arrival jitter
        t_arrival = t_capture + int(self._rng.uniform(lo, hi) * 1e6)
        _sleep_until(t_arrival)

        t_s = (t_capture - self._t0) / 1e9
        self._render(self._position(t_s))
        image = self._image.copy()
        if self.clock == 'camera':
            hw = self._cam_epoch_ns + int((t_capture - self._t0) * self.drift)
            return FrameInfo(True, image, now_ns(), hw_timestamp_ns=hw, camera_frame_id=k)
        return FrameInfo(True, image, now_ns())

    # -- drawing -------------------------------------------------------------------

    def _position(self, t: float) -> Optional[Tuple[float, float]]:
        cx, cy = self.width / 2.0, self.height / 2.0
        ax, ay = 0.35 * self.width, 0.3 * self.height
        w = 2.0 * math.pi * t / self.period_s
        if self.motion == 'figure8':
            return cx + ax * math.sin(w), cy + ay * math.sin(2.0 * w)
        if self.motion == 'circle':
            r = min(ax, ay)
            return cx + r * math.cos(w), cy + r * math.sin(w)
        if self.motion == 'still':
            return cx, cy
        with self._lock:
            return self._target

    def _render(self, pos: Optional[Tuple[float, float]]) -> None:
        self._image.fill(self.background)
        if pos is None:
            self._prev_pos = None
            return
        if self._prev_pos is not None:
            dx, dy = pos[0] - self._prev_pos[0], pos[1] - self._prev_pos[1]
            if dx * dx + dy * dy > 0.25:
                self._angle = math.degrees(math.atan2(dy, dx))
        self._prev_pos = pos
        cv2.ellipse(self._image, (int(round(pos[0])), int(round(pos[1]))), self.blob_axes,
                    self._angle, 0, 360, self.blob_level, -1)


def _sleep_until(t_ns: int) -> None:
    """Sleep until ``now_ns() >= t_ns`` (no spinning: a spin would hold the GIL)."""
    remaining = t_ns - now_ns()
    if remaining > 0:
        time.sleep(remaining / 1e9)
