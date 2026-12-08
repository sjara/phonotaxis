"""
Multi-threaded video processing worker classes.

This module provides the individual worker components that make up the
phonotaxis video-processing pipeline.  Each worker runs in its own
``threading.Thread`` and communicates with its neighbours through one of
two thread-safe channels defined in ``resultbus``:

* **ResultBus** (pub/sub) — ``CaptureWorker`` and ``FileCaptureWorker``
  publish raw frames to a named topic; any number of downstream workers
  subscribe and receive their own independent ``ResultRingBuffer`` queue.

* **SharedBuffer** (point-to-point) — each ``ProcessWorker`` writes its
  final ``WorkerResult`` into a dedicated ``SharedBuffer`` so the
  coordinating thread (e.g. ``VideoThread``) can poll results and emit Qt
  signals without holding any locks.

Pipeline overview::

    ┌───────────────────────┐   publish('capture')   ┌────────────────────┐
    │  CaptureWorker  /     │ ─────────────────────► │  ResultBus         │
    │  FileCaptureWorker    │                         └──────┬─────────────┘
    └───────────────────────┘                                │ subscribe()
                                                             ▼
                                                    ┌────────────────────┐
                                                    │  ProcessWorker     │
                                                    │  (+ strategy fn)   │
                                                    └──────┬─────────────┘
                                         try_write_result  │     │ publish (optional)
                                                           ▼     ▼
                                                    ┌─────────┐  ResultBus
                                                    │ Shared  │  (for chaining)
                                                    │ Buffer  │
                                                    └─────────┘
                                              ┌───────────────────────┐
                                              │  RecordWorker         │
                                              │  (subscribe('capture'))│
                                              └───────────────────────┘

Classes
-------
CaptureWorker
    Reads frames from a live ``VideoSource`` as fast as the camera allows
    and publishes each frame as a ``WorkerResult`` to a ``ResultBus``.

FileCaptureWorker
    Like ``CaptureWorker`` but for file-backed sources.  Supports
    rate-limiting, looping, pause/resume, and optional back-pressure
    (``wait_on_full``) to avoid flooding slow downstream subscribers.

ContourTracker
    Stateful, callable processing strategy.  Applies an optional
    circular/rectangular mask, inverts and thresholds the frame, and
    locates the largest dark contour.  Returns a dict with the processed
    frame, centroid, contour, and orientation.  Designed to be passed as
    the ``strategy`` argument of ``ProcessWorker``.

ProcessWorker
    Generic pipeline stage.  Subscribes to a ``ResultBus`` topic, passes
    each incoming ``WorkerResult`` through an arbitrary ``strategy``
    callable, and writes the output to a ``SharedBuffer`` for the
    coordinator.  Optionally re-publishes results to a second ``ResultBus``
    to enable chained or fan-out processing.

RecordWorker
    Subscribes to a ``ResultBus`` topic and writes frames to a video file
    via an ``ffmpeg`` subprocess (hardware-accelerated by default, with a
    ``libx264`` software fallback).  Recording can be started and stopped
    independently of the worker's run-loop.

No Qt dependencies — all classes are pure Python and suitable for use
outside a GUI context (e.g. benchmarks, unit tests).
"""
import time
import queue
import cv2
import numpy as np
import csv
import os
import subprocess
import threading
import warnings
from collections import deque
from typing import Callable, List, Optional
from .resultbus import WorkerResult, ResultBus, ResultRingBuffer, SharedBuffer

from .videosource import VideoSource, FrameInfo
from .timing import CaptureClock, CaptureTimer, FileClock, now_ns, probes


def _frame_meta(info: FrameInfo, t_capture_ns: int, source: CaptureClock) -> dict:
    """Per-frame clock metadata attached to every capture ``WorkerResult``."""
    return {
        't_capture_ns': t_capture_ns,
        't_capture_source': int(source),
        't_arrival_ns': info.t_arrival_ns,
        'hw_timestamp_ns': info.hw_timestamp_ns,
        'camera_frame_id': info.camera_frame_id,
        'source_index': info.source_index,
    }


class _CameraDropCounter:
    """Counts frames the camera produced but we never received (gaps in its frame counter)."""
    def __init__(self):
        self.dropped = 0
        self.known = False      # True once the camera has reported frame ids
        self._last = None

    def update(self, camera_frame_id):
        if camera_frame_id is None:
            return
        self.known = True
        if self._last is not None:
            gap = camera_frame_id - self._last - 1
            if gap > 0:
                self.dropped += gap
        self._last = camera_frame_id


class FrameRateMeter:
    """The frame rate the camera actually delivers, from capture times.

    Counts frames by the camera's frame counter when it has one (so frames
    dropped on the way do not lower the rate) and by received frames
    otherwise, over windows of about ``window_s`` of capture time.
    ``fps`` is 0.0 until the first window is complete.
    """
    def __init__(self, window_s: float = 1.0):
        self.window_ns = int(window_s * 1e9)
        self.fps: float = 0.0
        self._t0 = None
        self._n0 = 0
        self._n = 0

    def update(self, t_capture_ns: int, camera_frame_id: Optional[int] = None):
        n = camera_frame_id if camera_frame_id is not None else self._n
        self._n += 1
        if self._t0 is None or n < self._n0:          # start (or counter reset)
            self._t0, self._n0 = t_capture_ns, n
            return
        dt = t_capture_ns - self._t0
        if dt >= self.window_ns:
            self.fps = (n - self._n0) * 1e9 / dt
            self._t0, self._n0 = t_capture_ns, n


class CaptureWorker:
    """Reads frames from a VideoSource, publishes to ResultBus.

    Every published frame carries a ``frame_id`` (0, 1, 2, ... per captured
    frame) and clock metadata (see ``WorkerResult.meta``).  ``timestamp`` stays
    the wall-clock time at which the frame arrived.  ``t_capture_ns`` uses the
    camera's hardware timestamp when the source provides a valid one
    (``CaptureClock.CAMERA``) and the host arrival time otherwise
    (``CaptureClock.HOST``).

    ``fps`` is the rate the source reports when it opens (often the rate that
    was *requested*: a FLIR camera reports 210 even when its exposure time
    limits it to 50).  ``measured_fps`` is the rate actually delivered,
    from the capture times (``FrameRateMeter``); 0.0 for the first second.

    Args:
        host_offset_ms: Latency subtracted from the arrival time for HOST
            frames. Defaults to ``config.CAMERA_LATENCY_OFFSET_MS`` (or 0).
    """
    def __init__(self, video_source: VideoSource, publish_to_bus: ResultBus, name: str = 'capture',
                 host_offset_ms: Optional[float] = None):
        self.video_source = video_source
        self.publish_to_bus = publish_to_bus
        self.name = name
        self.running: bool = True
        self.ready_event = threading.Event()
        self.error_message: Optional[str] = None
        self.captured_count: int = 0
        self.capture_log = {}
        self.next_frame_id: int = 0
        self.clock = CaptureTimer(
            host_offset_ns=None if host_offset_ms is None else int(host_offset_ms * 1e6),
            name=name)
        self.camera_drops = _CameraDropCounter()
        self.rate = FrameRateMeter()

        # Properties cached during run()
        self.fps: float = 0.0
        self.frame_width: int = 0
        self.frame_height: int = 0

    def _ensure_grayscale(self, frame):
        if len(frame.shape) == 3:
            return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return frame

    def run(self):
        if not self.video_source.open():
            self.error_message = f"Failed to open video source: {self.video_source}"
            self.ready_event.set()
            return

        self.fps = self.video_source.fps
        self.frame_width = self.video_source.frame_width
        self.frame_height = self.video_source.frame_height
        self.ready_event.set()

        expect_hw = bool(getattr(self.video_source, 'provides_hw_timestamps', False))
        try:
            while self.running:
                info = self.video_source.read_frame()
                timestamp = time.time()
                if info.ok:
                    frame_id = self.next_frame_id
                    self.next_frame_id += 1
                    probes.stamp('arrival', frame_id, info.t_arrival_ns)
                    self.captured_count += 1
                    self.capture_log[timestamp] = self.captured_count
                    self.camera_drops.update(info.camera_frame_id)
                    t_capture, source = self.clock.stamp(
                        info.t_arrival_ns, info.hw_timestamp_ns, expect_hw)
                    self.rate.update(t_capture, info.camera_frame_id)
                    gray = self._ensure_grayscale(info.image)

                    result = WorkerResult(timestamp, {'frame': gray}, self.name,
                                          frame_id=frame_id,
                                          meta=_frame_meta(info, t_capture, source))
                    self.publish_to_bus.publish(result)
                else:
                    time.sleep(0.001)
        finally:
            self.video_source.release()

    @property
    def measured_fps(self) -> float:
        return self.rate.fps

    def stop(self):
        self.running = False


class FileCaptureWorker:
    """Reads frames from a VideoSource (file), publishes to ResultBus at controlled rate."""
    def __init__(
        self,
        video_source: VideoSource,
        publish_to_bus: ResultBus,
        fps_limit: Optional[float] = None,
        loop: bool = False,
        paused: bool = False,
        wait_on_full: bool = True,
        name: str = 'capture'
    ):
        self.video_source = video_source
        self.publish_to_bus = publish_to_bus
        self.fps_limit = fps_limit
        self.loop = loop
        self.paused = paused
        self.wait_on_full = wait_on_full
        self.name = name
        self.running: bool = True
        self.ready_event = threading.Event()
        self.error_message: Optional[str] = None
        self.captured_count: int = 0
        self.capture_log = {}
        self.next_frame_id: int = 0
        self.clock: Optional[FileClock] = None   # created in run(), once the file fps is known
        self.camera_drops = _CameraDropCounter()  # never "known" for files

        self.fps = 30.0
        self.frame_width = 0
        self.frame_height = 0

    @property
    def file_fps(self) -> float:
        return self.fps

    @property
    def measured_fps(self) -> float:
        """A file's frame rate is what its header says."""
        return self.fps

    @file_fps.setter
    def file_fps(self, value: float):
        self.fps = value

    def _ensure_grayscale(self, frame):
        if len(frame.shape) == 3:
            return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return frame

    def run(self):
        if not self.video_source.open():
            self.error_message = f"Failed to open video source: {self.video_source}"
            self.ready_event.set()
            return

        self.file_fps = self.video_source.fps
        self.frame_width = self.video_source.frame_width
        self.frame_height = self.video_source.frame_height
        self.ready_event.set()

        fps = self.fps_limit if self.fps_limit is not None else self.file_fps
        frame_interval = 1.0 / fps if fps > 0 else 0.0
        # Deterministic capture clock at the file's own frame rate (not fps_limit).
        self.clock = FileClock(self.file_fps)
        # Replay of a recording with a sidecar: reuse its frame ids and clocks.
        sidecar_row = getattr(self.video_source, 'sidecar_row', None)
        if getattr(self.video_source, 'sidecar', None) is None:
            sidecar_row = None
        
        last_frame_time = time.time()
        
        try:
            while self.running:
                if self.paused:
                    time.sleep(0.01)
                    continue

                if frame_interval > 0:
                    target_time = last_frame_time + frame_interval
                    sleep_dur = target_time - time.time()
                    if sleep_dur > 0.0015:
                        time.sleep(sleep_dur - 0.001)
                    while time.time() < target_time:
                        pass
                
                if self.wait_on_full:
                    while self.running:
                        any_full = False
                        with self.publish_to_bus._lock:
                            subs = self.publish_to_bus._subscribers.get(self.name, [])
                            for q in subs:
                                if q.full():
                                    any_full = True
                                    break
                        if any_full:
                            time.sleep(0.001)
                        else:
                            break

                if not self.running:
                    break

                last_frame_time = time.time()
                info = self.video_source.read_frame()

                if not info.ok:
                    if self.loop:
                        if self.video_source.set_position(0):
                            info = self.video_source.read_frame()
                            if not info.ok:
                                break
                        else:
                            break
                    else:
                        break
                frame = info.image
                        
                row = sidecar_row(info.source_index) if sidecar_row is not None else None
                if row is not None:
                    # Replay of a recording: original identity and clocks.
                    frame_id = row['frame_id']
                    self.next_frame_id = frame_id + 1
                    t_capture, source = row['t_capture_ns'], CaptureClock.SIDECAR
                    info.camera_frame_id = row['camera_frame_id']
                    info.hw_timestamp_ns = row['hw_timestamp_ns']
                    timestamp = row['wall_time']
                else:
                    frame_id = self.next_frame_id
                    self.next_frame_id += 1
                    t_capture, source = self.clock.stamp(frame_id)
                    timestamp = time.time()
                probes.stamp('arrival', frame_id, info.t_arrival_ns)
                self.captured_count += 1
                self.capture_log[timestamp] = self.captured_count
                gray = self._ensure_grayscale(frame)

                result = WorkerResult(timestamp, {'frame': gray}, self.name,
                                      frame_id=frame_id,
                                      meta=_frame_meta(info, t_capture, source))
                self.publish_to_bus.publish(result)
        finally:
            self.video_source.release()

    def stop(self):
        self.running = False


class ContourTracker:
    """Stateful strategy for contour-based dark-object tracking."""
    def __init__(self, threshold: int, minarea: int, tracking: bool = True, blur_sigma: float = 3.0):
        self.threshold: int = threshold
        self.minarea: int = minarea
        self.tracking: bool = tracking
        self.mask_enabled: bool = False
        self.mask_coords: Optional[list] = None
        self.mode: str = 'grayscale'
        self._cached_mask = None
        self._cached_key = None
        self.blur_sigma: float = blur_sigma

    def set_circular_mask(self, coords):
        self.mask_coords = coords
        self.mask_enabled = True

    def set_rectangular_mask(self, coords):
        self.mask_coords = coords
        self.mask_enabled = True

    def disable_mask(self):
        self.mask_enabled = False
        self.mask_coords = None
        self._cached_mask = None
        self._cached_key = None

    def apply_circular_mask(self, frame):
        if not self.mask_enabled or self.mask_coords is None or len(self.mask_coords) != 3:
            return frame
        height, width = frame.shape
        center_x, center_y, radius = self.mask_coords
        if radius <= 0:
            return frame
            
        key = (height, width, center_x, center_y, radius)
        if self._cached_key != key or self._cached_mask is None:
            y_coords, x_coords = np.ogrid[:height, :width]
            distance_sq = (x_coords - center_x)**2 + (y_coords - center_y)**2
            self._cached_mask = distance_sq > radius**2
            self._cached_key = key
            
        masked_frame = frame.copy()
        masked_frame[self._cached_mask] = 255
        return masked_frame

    def apply_rectangular_mask(self, frame):
        if not self.mask_enabled or self.mask_coords is None or len(self.mask_coords) != 4:
            return frame
        height, width = frame.shape
        x1, y1, x2, y2 = self.mask_coords
        x1 = max(0, x1)
        y1 = max(0, y1)
        x2 = min(width, x2) if x2 is not None else width
        y2 = min(height, y2) if y2 is not None else height
        if x1 >= x2 or y1 >= y2:
            return frame
            
        key = (height, width, x1, y1, x2, y2)
        if self._cached_key != key or self._cached_mask is None:
            mask = np.ones((height, width), dtype=np.bool_)
            mask[y1:y2, x1:x2] = False
            self._cached_mask = mask
            self._cached_key = key
            
        masked_frame = frame.copy()
        masked_frame[self._cached_mask] = 255
        return masked_frame

    def apply_mask(self, frame):
        if not self.mask_enabled or self.mask_coords is None:
            return frame
        if len(self.mask_coords) == 3:
            return self.apply_circular_mask(frame)
        elif len(self.mask_coords) == 4:
            return self.apply_rectangular_mask(frame)
        return frame

    def __call__(self, msg: WorkerResult) -> dict:
        timestamp = msg.timestamp
        frame = msg.data['frame']
        
        if not self.tracking:
            return {
                'frame': frame,
                'points': (),
                'contour': None,
                'orientations': (0.0,),
            }

        masked_frame = self.apply_mask(frame)
        max_value = 255
        inverted_frame = cv2.bitwise_not(masked_frame)
        
        blurred = cv2.GaussianBlur(inverted_frame, (0, 0), self.blur_sigma)
        ret, binary_frame = cv2.threshold(blurred, max_value - self.threshold,
                                          max_value, cv2.THRESH_BINARY)
        
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        binary_frame = cv2.morphologyEx(binary_frame, cv2.MORPH_CLOSE, kernel)
        
        contours, hierarchy = cv2.findContours(binary_frame, cv2.RETR_EXTERNAL,
                                               cv2.CHAIN_APPROX_SIMPLE)
        centroid = (-1, -1)
        orientation = 0
        largest_area = 0
        largest_contour = None

        if contours:
            for indc, cnt in enumerate(contours):
                area = cv2.contourArea(cnt)
                if area > largest_area:
                    largest_area = area
                    largest_contour = cnt
            if largest_contour is not None and largest_area > self.minarea:
                mom = cv2.moments(largest_contour)
                if mom["m00"] != 0:
                    cX = int(mom["m10"] / mom["m00"])
                    cY = int(mom["m01"] / mom["m00"])
                    centroid = (cX, cY)
                    orientation = np.arctan2(2*mom['mu11'], mom['mu20'] - mom['mu02'])/2

        points = (centroid,)
        orientations = (orientation,)

        if self.mode == 'grayscale':
            processed_frame = frame
        elif self.mode == 'binary':
            processed_frame = cv2.bitwise_not(binary_frame)
        else:
            processed_frame = frame

        return {
            'frame': processed_frame,
            'points': points,
            'contour': largest_contour,
            'orientations': orientations,
            'area': float(largest_area) if centroid != (-1, -1) else 0.0,
        }


class ProcessWorker:
    """Generic video-pipeline worker subscribing to ResultBus and writing to SharedBuffer."""
    def __init__(
        self,
        strategy: Callable,
        result_buffer: SharedBuffer,
        *,
        name: str = 'worker',
        bus: ResultBus,
        subscribe_to: str,
        publish_to_bus: Optional[ResultBus] = None,
        on_start: Optional[Callable] = None,
        on_stop: Optional[Callable] = None,
        latest_only: bool = False,
    ):
        self.strategy = strategy
        self.result_buffer = result_buffer
        self.name = name
        self.running: bool = True
        self.is_processing: bool = False
        self.processed_count: int = 0
        #: Inputs discarded unprocessed because a newer one was waiting (latest_only).
        self.skipped_count: int = 0
        self.latest_only: bool = latest_only
        self.timing_history = {}
        self.data_history = {}
        self.raw_buffer = None

        self._subscription_queue = bus.subscribe(subscribe_to)
        self._publish_bus = publish_to_bus
        self._on_start = on_start
        self._on_stop = on_stop

    def run(self):
        if self._on_start is not None:
            self._on_start()

        while self.running:
            try:
                msg = self._subscription_queue.get(timeout=0.05)
            except queue.Empty:
                continue

            if self.latest_only:
                while True:
                    try:
                        msg = self._subscription_queue.get_nowait()
                        self.skipped_count += 1
                    except queue.Empty:
                        break

            self.is_processing = True
            recv_time = time.time()
            probes.stamp(f'{self.name}.start', msg.frame_id)
            try:
                result_data = self.strategy(msg)
            finally:
                self.is_processing = False
            probes.stamp(f'{self.name}.end', msg.frame_id)

            timestamp = msg.timestamp
            emit_time = time.time()
            self.timing_history[timestamp] = (recv_time, emit_time)

            if result_data is not None:
                self.data_history[timestamp] = {
                    k: v for k, v in result_data.items() if k not in ('frame', 'contour')
                }
                self.processed_count += 1
                result = WorkerResult(
                    timestamp=timestamp,
                    data=result_data,
                    worker_name=self.name,
                    frame_id=msg.frame_id,
                    meta=msg.meta,
                )
                self.result_buffer.try_write_result(result)
                if self._publish_bus is not None:
                    self._publish_bus.publish(result)

        if self._on_stop is not None:
            self._on_stop()

    def stop(self):
        self.running = False


FALLBACK_ENCODER = 'libx264'
_encoder_cache: dict = {}
_encoder_cache_lock = threading.Lock()
_encoder_probing: dict = {}       # encoder -> Event, set when its running test is done


def _blank(v):
    return '' if v is None else v


def encoder_available(encoder: str) -> bool:
    """Return True if this machine's ffmpeg can actually open *encoder*.

    Encodes three frames of a synthetic source to the null muxer (~30 ms) and
    caches the answer per process.  This catches both encoders missing from the
    ffmpeg build and hardware encoders with no usable device or driver (e.g.
    ``h264_nvenc`` without ``libcuda``), which ``Popen`` alone cannot detect
    because ffmpeg only fails after it has started.
    """
    with _encoder_cache_lock:
        if encoder in _encoder_cache:
            return _encoder_cache[encoder]
        running = _encoder_probing.get(encoder)
        if running is None:
            _encoder_probing[encoder] = threading.Event()
    if running is not None:          # another thread is testing it: wait for its answer
        running.wait(15)
        with _encoder_cache_lock:
            return _encoder_cache.get(encoder, False)
    cmd = [
        'ffmpeg', '-hide_banner', '-loglevel', 'error',
        '-f', 'lavfi', '-i', 'color=c=gray:s=256x256:d=0.1',
        '-frames:v', '3', '-pix_fmt', 'yuv420p', '-c:v', encoder,
        '-f', 'null', '-',
    ]
    try:
        ok = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=10).returncode == 0
    except Exception:                # OSError, TimeoutExpired, ...: not usable
        ok = False
    with _encoder_cache_lock:
        _encoder_cache[encoder] = ok
        _encoder_probing.pop(encoder).set()
    return ok


def resolve_encoder(encoder: str) -> str:
    """Return *encoder* if usable, otherwise ``FALLBACK_ENCODER`` if that is usable."""
    if encoder_available(encoder):
        return encoder
    if encoder != FALLBACK_ENCODER and encoder_available(FALLBACK_ENCODER):
        print(f"[RecordWorker] Encoder '{encoder}' is not usable on this machine; "
              f"falling back to '{FALLBACK_ENCODER}'.")
        return FALLBACK_ENCODER
    print(f"[RecordWorker] WARNING: neither '{encoder}' nor '{FALLBACK_ENCODER}' is usable "
          f"(is ffmpeg installed?). Recording will fail.")
    return encoder


def encoder_checked(encoder: str) -> bool:
    """True once *encoder* has been tested (``encoder_available`` answers at once)."""
    with _encoder_cache_lock:
        return encoder in _encoder_cache


def prewarm_encoder(encoder: str = 'h264_nvenc') -> None:
    """Test *encoder* (and the fallback) on a background thread, so that
    ``encoder_available`` answers from its cache later.  The test runs ffmpeg
    for about half a second; this keeps it off the GUI and record threads."""
    with _encoder_cache_lock:
        if encoder in _encoder_cache:
            return
    threading.Thread(target=resolve_encoder, args=(encoder,), daemon=True,
                     name='encoder-probe').start()


class _RecordingSession:
    """One requested output file, bounded by capture timestamps [t_start, t_stop]."""
    __slots__ = ('filepath', 'fps', 'encoder', 't_start', 't_stop', 'failed',
                 'written', 'dropped', 'last_frame_id', 'sidecar_file', 'sidecar')

    def __init__(self, filepath, fps, encoder, t_start):
        self.filepath = filepath
        self.fps = fps
        self.encoder = encoder
        self.t_start = t_start
        self.t_stop: Optional[float] = None
        self.failed = False
        self.written = 0
        self.dropped = 0              # gaps in frame_id between consecutive written frames
        self.last_frame_id: Optional[int] = None
        self.sidecar_file = None
        self.sidecar = None


SIDECAR_COLUMNS = ('frame_id', 'camera_frame_id', 't_capture_ns', 't_capture_source',
                   't_arrival_ns', 'hw_timestamp_ns', 'wall_time')


def sidecar_path(video_path: str) -> str:
    """Path of the per-frame sidecar CSV written next to *video_path*."""
    root, _ = os.path.splitext(video_path)
    return root + '.frames.csv'


class EveryNth:
    """
    Recorder ``select``: keep frames with ``frame_id % k == offset``.

    Selection is by frame_id, not by counting arrivals, so dropped frames do
    not shift which frames are kept (a 210 fps camera with ``k=7`` gives a
    30 fps copy whose frames stay on the same grid).
    """

    def __init__(self, k: int, offset: int = 0):
        if k < 1:
            raise ValueError("k must be >= 1")
        self.k = int(k)
        self.offset = int(offset) % self.k

    def __call__(self, frame_id: int) -> bool:
        return frame_id % self.k == self.offset

    def count_between(self, a: int, b: int) -> int:
        """Number of selected frame_ids strictly between *a* and *b*."""
        if b <= a + 1:
            return 0

        def upto(n):   # selected ids in [0, n)
            return (n - self.offset + self.k - 1) // self.k if n > self.offset else 0
        return upto(b) - upto(a + 1)


class CropTransform:
    """
    Recorder ``transform``: a fixed-size crop around the tracked animal.

    The center is read from a ``LatestValue`` holding ``(cx, cy)`` (the
    ``VideoThread`` keeps one, ``tracker_center``, written by the main chain
    on every tracked frame).  When it is a ``LatestHistory`` (as
    ``tracker_center`` is), each frame is cropped around the centroid of the
    newest tracked frame at or before it, even when the recorder runs behind
    the tracking; otherwise around the newest centroid.  The crop is taken from the raw captured image,
    clamped inside it (zero-padded if the image is smaller than the crop),
    so every output frame has the same size.

    ``update_every`` > 1 moves the crop only on frames with ``frame_id %
    update_every == 0`` (less jitter).  Until a center is known the image
    center (or ``default_center``) is used.

    Sidecar columns: the crop box (``crop_x``, ``crop_y``, ``crop_w``,
    ``crop_h``) and the frame_id of the center used (``crop_center_frame_id``,
    -1 if none).
    """

    columns = ('crop_x', 'crop_y', 'crop_w', 'crop_h', 'crop_center_frame_id')

    def __init__(self, size, center, update_every: int = 1, default_center=None):
        self.w, self.h = (size, size) if np.isscalar(size) else (int(size[0]), int(size[1]))
        self.center = center
        self.update_every = max(1, int(update_every))
        self.default_center = default_center
        self._box = None
        self._center_fid = -1

    def _new_box(self, shape, frame_id):
        H, W = shape[:2]
        if self.center is None:
            item = None
        elif hasattr(self.center, 'at'):       # LatestHistory: the centroid of this frame or before
            item = self.center.at(frame_id)
        else:
            item = self.center.read()
        if item is not None and item.value is not None:
            cx, cy = item.value
            self._center_fid = -1 if item.frame_id is None else int(item.frame_id)
        else:
            cx, cy = self.default_center if self.default_center is not None else (W / 2.0, H / 2.0)
            self._center_fid = -1
        x0 = int(round(cx - self.w / 2.0))
        y0 = int(round(cy - self.h / 2.0))
        x0 = max(0, min(max(0, W - self.w), x0))
        y0 = max(0, min(max(0, H - self.h), y0))
        self._box = (x0, y0, self.w, self.h)

    def __call__(self, image, msg):
        fid = msg.frame_id if msg.frame_id is not None else 0
        if self._box is None or fid % self.update_every == 0:
            self._new_box(image.shape, fid)
        x0, y0, w, h = self._box
        crop = image[y0:y0 + h, x0:x0 + w]
        if crop.shape[0] != h or crop.shape[1] != w:
            padded = np.zeros((h, w) + image.shape[2:], dtype=image.dtype)
            padded[:crop.shape[0], :crop.shape[1]] = crop
            crop = padded
        return np.ascontiguousarray(crop), (x0, y0, w, h, self._center_fid)


class RecordWorker:
    """Reads from a subscription queue, writes frames via FFMPEG subprocess.

    Recording is requested with ``start_recording``/``stop_recording`` from any
    thread, but the ffmpeg process is only ever opened, written and closed on
    the record thread.  Each request becomes a session bounded by wall-clock
    times; a frame is written to the session whose ``[t_start, t_stop]`` window
    contains the frame's *capture* timestamp.  Consequently:

    * frames still queued from before ``start_recording`` are not written;
    * frames captured before ``stop_recording`` but still queued are written;
    * a new ``start_recording`` (with or without a ``stop_recording``) closes
      the previous file and opens a new one.

    The current file is finalised once a frame past ``t_stop`` arrives, or when
    the queue has been idle for ``stop_grace`` seconds after ``t_stop``, or when
    the worker stops.

    Next to each video a sidecar ``<video>.frames.csv`` lists every written
    frame (``SIDECAR_COLUMNS``).  Frames lost before writing (subscription
    queue overflow) show up as gaps in its ``frame_id`` column; they are
    counted per file and in ``dropped_count``, and a warning is printed when a
    file closes with drops.

    Optional ``select(frame_id) -> bool`` keeps only some frames (e.g.
    ``EveryNth(7)`` for a 30 fps copy of a 210 fps camera; drops are then
    counted among selected frames only), and ``transform(image, msg) ->
    (image, extra)`` changes each written frame (e.g. ``CropTransform``);
    ``transform.columns`` names the *extra* values added to the sidecar.

    The default queue holds 420 frames (2 s at 210 fps).  Memory is only used
    when the encoder falls behind: about 1.5 MB per 1440x1080 frame, so up to
    ~650 MB in the worst case.
    """
    def __init__(
        self,
        bus: ResultBus,
        subscribe_to: str,
        name: str = 'recorder',
        queue_size: int = 420,
        stop_grace: float = 0.1,
        write_sidecar: bool = True,
        select=None,
        transform=None,
    ):
        self.name = name
        self.select = select
        self.transform = transform
        self.running: bool = True
        self.stop_grace = stop_grace
        self._ffmpeg_process: Optional[subprocess.Popen] = None
        self._frame_size = None
        self.recorded_count: int = 0
        self.dropped_count: int = 0
        self.write_sidecar = write_sidecar
        #: (filepath, frames written, frames dropped) for every finished file.
        self.finished_files: List[tuple] = []

        # Parameters of the most recent request (kept for introspection / write_frame)
        self.filepath: Optional[str] = None
        self.fps: float = 30.0
        self.encoder: str = 'h264_nvenc'

        self._session_lock = threading.Lock()
        self._pending = deque()  # requested sessions not yet opened (guarded by _session_lock)
        self._last_requested: Optional[_RecordingSession] = None
        self._current: Optional[_RecordingSession] = None  # record thread only

        self._subscription_queue = bus.subscribe(subscribe_to, maxsize=queue_size)
        self._thread_started = False
        self._thread_ident = None
        prewarm_encoder(self.encoder)

    @property
    def recording(self) -> bool:
        """True between ``start_recording`` and ``stop_recording``."""
        s = self._last_requested
        return s is not None and s.t_stop is None

    def initialize_writer(self, filepath, fps, frame_size, encoder='h264_nvenc'):
        # Checked here, on the record thread, not in start_recording(): the
        # check can run ffmpeg (~0.5 s), which would freeze the GUI thread.
        encoder = resolve_encoder(encoder)
        self.encoder = encoder
        if self._current is not None:
            self._current.encoder = encoder
        self._frame_size = frame_size
        width, height = frame_size
        
        cmd = [
            'ffmpeg',
            '-y',
            '-f', 'rawvideo',
            '-vcodec', 'rawvideo',
            '-s', f'{width}x{height}',
            '-pix_fmt', 'gray',
            '-r', str(fps),
            '-thread_queue_size', '2048',
            '-i', '-',
            '-c:v', encoder,
            '-bufsize', '6M',
            '-pix_fmt', 'yuv420p',
            filepath
        ]
        
        try:
            self._ffmpeg_process = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except Exception as e:
            print(f"Failed to start ffmpeg with {encoder}: {e}")
            self._ffmpeg_process = None

    def release_writer(self):
        if self._thread_started and threading.get_ident() != self._thread_ident:
            return
            
        proc = self._ffmpeg_process
        if proc is not None:
            self._ffmpeg_process = None
            if proc.stdin:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def terminate_writer(self):
        proc = self._ffmpeg_process
        if proc is not None:
            self._ffmpeg_process = None
            try:
                proc.kill()
                proc.wait()
            except Exception:
                pass

    def start_recording(self, filepath, fps, encoder='h264_nvenc'):
        """Request a new output file starting now (closes any file in progress).

        Returns at once (safe to call from the GUI thread): the file is opened,
        and the encoder checked, on the record thread when its first frame
        arrives."""
        now = time.time()
        session = _RecordingSession(filepath, fps, encoder, now)
        with self._session_lock:
            prev = self._last_requested
            if prev is not None and prev.t_stop is None:
                prev.t_stop = now
            self._pending.append(session)
            self._last_requested = session
        self.filepath = filepath
        self.fps = fps
        self.encoder = encoder

    def stop_recording(self):
        """End the current file at this instant; it is finalised on the record thread."""
        with self._session_lock:
            s = self._last_requested
            if s is not None and s.t_stop is None:
                s.t_stop = time.time()

    def write_frame(self, timestamp, frame) -> bool:
        """Write one frame to the open ffmpeg process (opening it if needed).

        Returns False if ffmpeg could not be started or the write failed; the
        writer is then torn down and an error is printed once.
        """
        if self._ffmpeg_process is None and self.filepath is not None:
            height, width = frame.shape[:2]
            self.initialize_writer(self.filepath, self.fps, (width, height), self.encoder)
            if self._ffmpeg_process is None:
                return False
            
        if self._ffmpeg_process is not None and self._ffmpeg_process.stdin is not None:
            try:
                self._ffmpeg_process.stdin.write(frame.tobytes())
                self.recorded_count += 1
                return True
            except Exception as e:
                rc = self._ffmpeg_process.poll() if hasattr(self._ffmpeg_process, 'poll') else None
                print(f"Error writing to ffmpeg ({self.filepath}, exit code {rc}): {e}. "
                      f"Recording to this file is aborted.")
                self.terminate_writer()
        return False

    def _open_sidecar(self, cur: _RecordingSession):
        if not self.write_sidecar:
            return
        try:
            cur.sidecar_file = open(sidecar_path(cur.filepath), 'w', newline='')
            cur.sidecar = csv.writer(cur.sidecar_file)
            cur.sidecar.writerow(SIDECAR_COLUMNS + tuple(getattr(self.transform, 'columns', ())))
        except OSError as e:
            print(f"[RecordWorker] Could not open sidecar for {cur.filepath}: {e}")
            cur.sidecar_file = cur.sidecar = None

    def _write_sidecar_row(self, cur: _RecordingSession, msg: WorkerResult, extra=()):
        if cur.sidecar is None:
            return
        m = msg.meta
        cur.sidecar.writerow((
            '' if msg.frame_id is None else msg.frame_id,
            _blank(m.get('camera_frame_id')), _blank(m.get('t_capture_ns')),
            _blank(m.get('t_capture_source')), _blank(m.get('t_arrival_ns')),
            _blank(m.get('hw_timestamp_ns')), repr(msg.timestamp),
        ) + tuple(_blank(v) for v in (extra or ())))

    def _close_current(self):
        self.release_writer()
        cur = self._current
        if cur is not None:
            if cur.sidecar_file is not None:
                try:
                    cur.sidecar_file.close()
                except OSError:
                    pass
                cur.sidecar_file = cur.sidecar = None
            self.finished_files.append((cur.filepath, cur.written, cur.dropped))
            if cur.dropped:
                msg = (f"[RecordWorker] {cur.filepath}: {cur.dropped} frame(s) dropped before "
                       f"writing ({cur.written} written). See the frame_id gaps in "
                       f"{sidecar_path(cur.filepath)}.")
                print(msg)
                warnings.warn(msg, RuntimeWarning, stacklevel=2)
        self._current = None

    def _open_next(self, timestamp) -> Optional[_RecordingSession]:
        """Pop the pending session whose window contains *timestamp*, if any."""
        with self._session_lock:
            while self._pending:
                s = self._pending[0]
                if s.t_stop is not None and timestamp > s.t_stop:
                    self._pending.popleft()  # ended before any frame reached it
                    continue
                if timestamp >= s.t_start:
                    return self._pending.popleft()
                return None
        return None

    def _handle(self, msg: Optional[WorkerResult]):
        """Route one queued frame (or an idle tick if *msg* is None) to the right file."""
        if msg is None:
            cur = self._current
            if cur is not None and cur.t_stop is not None and time.time() - cur.t_stop > self.stop_grace:
                self._close_current()
            return

        ts = msg.timestamp
        cur = self._current
        if cur is not None and cur.t_stop is not None and ts > cur.t_stop:
            self._close_current()
            cur = None
        if cur is None:
            cur = self._open_next(ts)
            if cur is None:
                return
            self._current = cur
            self.filepath, self.fps, self.encoder = cur.filepath, cur.fps, cur.encoder
            self._open_sidecar(cur)
        if cur.failed or ts < cur.t_start:
            return
        frame = msg.data.get('frame')
        if frame is None:
            return
        fid = msg.frame_id
        if self.select is not None and fid is not None and not self.select(fid):
            return
        extra = ()
        if self.transform is not None:
            frame, extra = self.transform(frame, msg)
        if not self.write_frame(ts, frame):
            cur.failed = True
            return
        cur.written += 1
        if fid is not None:
            if cur.last_frame_id is not None and fid > cur.last_frame_id + 1:
                gap = self._missing_between(cur.last_frame_id, fid)
                cur.dropped += gap
                self.dropped_count += gap
            cur.last_frame_id = fid
        self._write_sidecar_row(cur, msg, extra)

    def _missing_between(self, a: int, b: int) -> int:
        """Frames that should have been written between frame_ids *a* and *b*."""
        if self.select is None:
            return b - a - 1
        count = getattr(self.select, 'count_between', None)
        if count is not None:
            return count(a, b)
        if b - a > 100_000:   # don't scan absurd gaps
            return b - a - 1
        return sum(1 for f in range(a + 1, b) if self.select(f))

    def run(self):
        self._thread_started = True
        self._thread_ident = threading.get_ident()
        
        try:
            while self.running:
                try:
                    msg = self._subscription_queue.get(timeout=0.01)
                except queue.Empty:
                    msg = None
                self._handle(msg)
            # Capture has already stopped (sequential shutdown): flush what is queued.
            while True:
                try:
                    self._handle(self._subscription_queue.get_nowait())
                except queue.Empty:
                    break
        finally:
            self._close_current()

    def stop(self):
        self.running = False
