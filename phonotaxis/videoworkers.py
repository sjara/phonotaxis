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
import subprocess
import threading
from collections import deque
from typing import Callable, List, Optional
from .resultbus import WorkerResult, ResultBus, ResultRingBuffer, SharedBuffer

from .videosource import VideoSource


class CaptureWorker:
    """Reads frames from a VideoSource, publishes to ResultBus."""
    def __init__(self, video_source: VideoSource, publish_to_bus: ResultBus, name: str = 'capture'):
        self.video_source = video_source
        self.publish_to_bus = publish_to_bus
        self.name = name
        self.running: bool = True
        self.ready_event = threading.Event()
        self.error_message: Optional[str] = None
        self.captured_count: int = 0
        self.capture_log = {}
        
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

        try:
            while self.running:
                ret, frame = self.video_source.read()
                timestamp = time.time()
                if ret:
                    self.captured_count += 1
                    self.capture_log[timestamp] = self.captured_count
                    gray = self._ensure_grayscale(frame)
                    
                    result = WorkerResult(timestamp, {'frame': gray}, self.name)
                    self.publish_to_bus.publish(result)
                else:
                    time.sleep(0.001)
        finally:
            self.video_source.release()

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
        
        self.fps = 30.0
        self.frame_width = 0
        self.frame_height = 0

    @property
    def file_fps(self) -> float:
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
                ret, frame = self.video_source.read()
                
                if not ret:
                    if self.loop:
                        if self.video_source.set_position(0):
                            ret, frame = self.video_source.read()
                            if not ret:
                                break
                        else:
                            break
                    else:
                        break
                        
                self.captured_count += 1
                timestamp = time.time()
                self.capture_log[timestamp] = self.captured_count
                gray = self._ensure_grayscale(frame)
                
                result = WorkerResult(timestamp, {'frame': gray}, self.name)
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
                    except queue.Empty:
                        break

            self.is_processing = True
            recv_time = time.time()
            try:
                result_data = self.strategy(msg)
            finally:
                self.is_processing = False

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
    cmd = [
        'ffmpeg', '-hide_banner', '-loglevel', 'error',
        '-f', 'lavfi', '-i', 'color=c=gray:s=256x256:d=0.1',
        '-frames:v', '3', '-pix_fmt', 'yuv420p', '-c:v', encoder,
        '-f', 'null', '-',
    ]
    try:
        ok = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    with _encoder_cache_lock:
        _encoder_cache[encoder] = ok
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


class _RecordingSession:
    """One requested output file, bounded by capture timestamps [t_start, t_stop]."""
    __slots__ = ('filepath', 'fps', 'encoder', 't_start', 't_stop', 'failed')

    def __init__(self, filepath, fps, encoder, t_start):
        self.filepath = filepath
        self.fps = fps
        self.encoder = encoder
        self.t_start = t_start
        self.t_stop: Optional[float] = None
        self.failed = False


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
    """
    def __init__(
        self,
        bus: ResultBus,
        subscribe_to: str,
        name: str = 'recorder',
        queue_size: int = 128,
        stop_grace: float = 0.1,
    ):
        self.name = name
        self.running: bool = True
        self.stop_grace = stop_grace
        self._ffmpeg_process: Optional[subprocess.Popen] = None
        self._frame_size = None
        self.recorded_count: int = 0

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

    @property
    def recording(self) -> bool:
        """True between ``start_recording`` and ``stop_recording``."""
        s = self._last_requested
        return s is not None and s.t_stop is None

    def initialize_writer(self, filepath, fps, frame_size, encoder='h264_nvenc'):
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
        """Request a new output file starting now (closes any file in progress)."""
        encoder = resolve_encoder(encoder)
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

    def _close_current(self):
        self.release_writer()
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
        if cur.failed or ts < cur.t_start:
            return
        frame = msg.data.get('frame')
        if frame is not None and not self.write_frame(ts, frame):
            cur.failed = True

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
