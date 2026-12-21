# Walkthrough: Generic Composition-Based ProcessWorker

## Summary

Refactored the phonotaxis video processing pipeline from bespoke worker classes to a single generic `ProcessWorker` that uses **composition** (injected strategy callables) instead of inheritance. Added a `ResultBus` pub/sub channel for clean inter-worker communication, replacing the fragile monkey-patching and internal buffer access patterns.

## Changes Made

### New Files

#### [resultbus.py](file:///home/jaralab/src/phonotaxis/phonotaxis/resultbus.py)
- **`WorkerResult`** dataclass — generic container with `timestamp`, `data` (dict), and `worker_name`
- **`ResultBus`** — thread-safe pub/sub channel with bounded queues and drop-oldest policy for backpressure

---

### Modified Files

#### [videoworkers.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videoworkers.py)

```diff:videoworkers.py
import time
import cv2
import numpy as np
import subprocess
from typing import List, Optional
from .sharedbuffer import SharedFrameBuffer, ResultBuffer

class CaptureWorker:
    """Reads frames from cv2.VideoCapture, fans out to multiple buffers."""
    def __init__(self, cap: cv2.VideoCapture,
                 process_buffers: List[SharedFrameBuffer],
                 record_buffer: SharedFrameBuffer):
        self.cap = cap
        self.process_buffers = process_buffers
        self.record_buffer = record_buffer
        self.running: bool = True
        self.recording: bool = False

    def _ensure_grayscale(self, frame):
        if len(frame.shape) == 3:
            return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return frame

    def run(self):
        while self.running:
            ret, frame = self.cap.read()
            timestamp = time.time()
            if ret:
                gray = self._ensure_grayscale(frame)
                
                for buf in self.process_buffers:
                    buf.try_write(timestamp, gray)
                
                if self.recording and self.record_buffer is not None:
                    self.record_buffer.try_write(timestamp, gray)
            else:
                # To prevent tight loop on failure, sleep briefly
                time.sleep(0.001)

    def stop(self):
        self.running = False


class ProcessWorker:
    """Reads from raw_buffer, runs process_frame logic, writes to result_buffer."""
    def __init__(self, raw_buffer: SharedFrameBuffer, result_buffer: ResultBuffer,
                 threshold: int, minarea: int, tracking: bool = True):
        self.raw_buffer = raw_buffer
        self.result_buffer = result_buffer
        
        self.threshold: int = threshold
        self.minarea: int = minarea
        self.tracking: bool = tracking
        self.mask_enabled: bool = False
        self.mask_coords: Optional[list] = None
        self.mode: str = 'grayscale'
        
        self.running: bool = True
        
    def set_circular_mask(self, coords):
        self.mask_coords = coords
        self.mask_enabled = True

    def set_rectangular_mask(self, coords):
        self.mask_coords = coords
        self.mask_enabled = True

    def disable_mask(self):
        self.mask_enabled = False
        self.mask_coords = None

    def run(self):
        while self.running:
            item = self.raw_buffer.read_blocking(timeout=0.05)
            if item is None:
                continue
            timestamp, frame = item
            processed_frame, points, contour, orientations = self.process_frame(frame)
            self.result_buffer.try_write_result(timestamp, processed_frame, points, contour)

    def apply_circular_mask(self, frame):
        if not self.mask_enabled or self.mask_coords is None or len(self.mask_coords) != 3:
            return frame
        masked_frame = frame.copy()
        height, width = frame.shape
        center_x, center_y, radius = self.mask_coords
        if radius <= 0:
            return frame
        y_coords, x_coords = np.ogrid[:height, :width]
        distance_from_center = np.sqrt((x_coords - center_x)**2 + (y_coords - center_y)**2)
        mask_outside_circle = distance_from_center > radius
        masked_frame[mask_outside_circle] = 255
        return masked_frame

    def apply_rectangular_mask(self, frame):
        if not self.mask_enabled or self.mask_coords is None or len(self.mask_coords) != 4:
            return frame
        masked_frame = frame.copy()
        height, width = frame.shape
        x1, y1, x2, y2 = self.mask_coords
        x1 = max(0, x1)
        y1 = max(0, y1)
        x2 = min(width, x2) if x2 is not None else width
        y2 = min(height, y2) if y2 is not None else height
        if x1 >= x2 or y1 >= y2:
            return frame
        mask = np.ones_like(frame) * 255
        mask[y1:y2, x1:x2] = 0
        masked_frame[mask == 255] = 255
        return masked_frame

    def apply_mask(self, frame):
        if not self.mask_enabled or self.mask_coords is None:
            return frame
        if len(self.mask_coords) == 3:
            return self.apply_circular_mask(frame)
        elif len(self.mask_coords) == 4:
            return self.apply_rectangular_mask(frame)
        return frame

    def process_frame(self, frame):
        if not self.tracking:
            return (frame, (), None)
        
        masked_frame = self.apply_mask(frame)
        
        max_value = 255
        inverted_frame = cv2.bitwise_not(masked_frame)
        ret, binary_frame = cv2.threshold(inverted_frame, max_value-self.threshold,
                                          max_value, cv2.THRESH_BINARY)
        contours, hierarchy = cv2.findContours(binary_frame, cv2.RETR_EXTERNAL,
                                               cv2.CHAIN_APPROX_SIMPLE)
        centroid = (-1,-1)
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
                    orientation = np.arctan2(2*mom['m11'], mom['m20'] - mom['m02'])/2
        points = (centroid,)
        orientations = (orientation,)
        if self.mode == 'grayscale':
            processed_frame = frame
        elif self.mode == 'binary':
            processed_frame = cv2.bitwise_not(binary_frame)
        else:
            processed_frame = frame
            
        return (processed_frame, points, largest_contour, orientations)

    def stop(self):
        self.running = False

class RecordWorker:
    """Reads from record_buffer, writes frames via FFMPEG subprocess (GPU-accelerated)."""
    def __init__(self, record_buffer: SharedFrameBuffer):
        self.record_buffer = record_buffer
        self.running: bool = True
        self._ffmpeg_process: Optional[subprocess.Popen] = None
        self._frame_size = None

    def initialize_writer(self, filepath, fps, frame_size, encoder='h264_nvenc'):
        self._frame_size = frame_size
        width, height = frame_size
        
        # Build ffmpeg command
        cmd = [
            'ffmpeg',
            '-y', # Overwrite
            '-f', 'rawvideo',
            '-vcodec', 'rawvideo',
            '-s', f'{width}x{height}',
            '-pix_fmt', 'gray', # Mono camera
            '-r', str(fps),
            '-i', '-', # Read from stdin
            '-c:v', encoder,
            '-pix_fmt', 'yuv420p', # For compatibility
            filepath
        ]
        
        try:
            # We want to see output to stderr for debugging ffmpeg issues
            self._ffmpeg_process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except Exception as e:
            print(f"Failed to start ffmpeg with {encoder}: {e}")
            cmd[cmd.index(encoder)] = 'libx264'
            try:
                self._ffmpeg_process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            except Exception as e:
                print(f"Failed to start ffmpeg fallback: {e}")
                self._ffmpeg_process = None

    def release_writer(self):
        if self._ffmpeg_process is not None:
            if self._ffmpeg_process.stdin:
                self._ffmpeg_process.stdin.close()
            self._ffmpeg_process.wait()
            self._ffmpeg_process = None

    def run(self):
        while self.running:
            item = self.record_buffer.read_blocking(timeout=0.05)
            if item is None:
                continue
            timestamp, frame = item
            if self._ffmpeg_process is not None and self._ffmpeg_process.stdin is not None:
                try:
                    self._ffmpeg_process.stdin.write(frame.tobytes())
                except Exception as e:
                    print(f"Error writing to ffmpeg: {e}")
                    # stop recording if writing fails?
                    pass

    def stop(self):
        self.running = False
        self.release_writer()
===
import time
import queue
import cv2
import numpy as np
import subprocess
from typing import Callable, List, Optional
from .sharedbuffer import SharedFrameBuffer, ResultBuffer
from .resultbus import WorkerResult, ResultBus


class CaptureWorker:
    """Reads frames from cv2.VideoCapture, fans out to multiple buffers."""
    def __init__(self, cap: cv2.VideoCapture,
                 process_buffers: List[SharedFrameBuffer],
                 record_buffer: SharedFrameBuffer):
        self.cap = cap
        self.process_buffers = process_buffers
        self.record_buffer = record_buffer
        self.running: bool = True
        self.recording: bool = False

    def _ensure_grayscale(self, frame):
        if len(frame.shape) == 3:
            return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return frame

    def run(self):
        while self.running:
            ret, frame = self.cap.read()
            timestamp = time.time()
            if ret:
                gray = self._ensure_grayscale(frame)
                
                for buf in self.process_buffers:
                    buf.try_write(timestamp, gray)
                
                if self.recording and self.record_buffer is not None:
                    self.record_buffer.try_write(timestamp, gray)
            else:
                # To prevent tight loop on failure, sleep briefly
                time.sleep(0.001)

    def stop(self):
        self.running = False


class ContourTracker:
    """
    Stateful strategy for contour-based dark-object tracking.

    Extracted from the original ProcessWorker.process_frame logic.
    Implements ``__call__`` so it can be injected into a generic
    ``ProcessWorker``.

    Call signature: ``(timestamp, frame) -> dict``
    """

    def __init__(self, threshold: int, minarea: int, tracking: bool = True):
        self.threshold: int = threshold
        self.minarea: int = minarea
        self.tracking: bool = tracking
        self.mask_enabled: bool = False
        self.mask_coords: Optional[list] = None
        self.mode: str = 'grayscale'

    # -- Mask helpers ------------------------------------------------

    def set_circular_mask(self, coords):
        self.mask_coords = coords
        self.mask_enabled = True

    def set_rectangular_mask(self, coords):
        self.mask_coords = coords
        self.mask_enabled = True

    def disable_mask(self):
        self.mask_enabled = False
        self.mask_coords = None

    def apply_circular_mask(self, frame):
        if not self.mask_enabled or self.mask_coords is None or len(self.mask_coords) != 3:
            return frame
        masked_frame = frame.copy()
        height, width = frame.shape
        center_x, center_y, radius = self.mask_coords
        if radius <= 0:
            return frame
        y_coords, x_coords = np.ogrid[:height, :width]
        distance_from_center = np.sqrt((x_coords - center_x)**2 + (y_coords - center_y)**2)
        mask_outside_circle = distance_from_center > radius
        masked_frame[mask_outside_circle] = 255
        return masked_frame

    def apply_rectangular_mask(self, frame):
        if not self.mask_enabled or self.mask_coords is None or len(self.mask_coords) != 4:
            return frame
        masked_frame = frame.copy()
        height, width = frame.shape
        x1, y1, x2, y2 = self.mask_coords
        x1 = max(0, x1)
        y1 = max(0, y1)
        x2 = min(width, x2) if x2 is not None else width
        y2 = min(height, y2) if y2 is not None else height
        if x1 >= x2 or y1 >= y2:
            return frame
        mask = np.ones_like(frame) * 255
        mask[y1:y2, x1:x2] = 0
        masked_frame[mask == 255] = 255
        return masked_frame

    def apply_mask(self, frame):
        if not self.mask_enabled or self.mask_coords is None:
            return frame
        if len(self.mask_coords) == 3:
            return self.apply_circular_mask(frame)
        elif len(self.mask_coords) == 4:
            return self.apply_rectangular_mask(frame)
        return frame

    # -- Core processing ---------------------------------------------

    def __call__(self, timestamp: float, frame: np.ndarray) -> dict:
        """
        Process a single frame.

        Returns:
            dict with keys: processed_frame, points, contour, orientations
        """
        if not self.tracking:
            return {
                'processed_frame': frame,
                'points': (),
                'contour': None,
                'orientations': (0.0,),
            }

        masked_frame = self.apply_mask(frame)

        max_value = 255
        inverted_frame = cv2.bitwise_not(masked_frame)
        ret, binary_frame = cv2.threshold(inverted_frame, max_value - self.threshold,
                                          max_value, cv2.THRESH_BINARY)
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
                    orientation = np.arctan2(2*mom['m11'], mom['m20'] - mom['m02'])/2

        points = (centroid,)
        orientations = (orientation,)

        if self.mode == 'grayscale':
            processed_frame = frame
        elif self.mode == 'binary':
            processed_frame = cv2.bitwise_not(binary_frame)
        else:
            processed_frame = frame

        return {
            'processed_frame': processed_frame,
            'points': points,
            'contour': largest_contour,
            'orientations': orientations,
        }


class ProcessWorker:
    """
    Generic video-pipeline worker.

    Handles buffer I/O, lifecycle, and inter-worker notification.
    Domain logic is injected as a *strategy* callable — no subclassing
    required.

    Two input modes (mutually exclusive):

    1. **Frame mode** — reads from a ``SharedFrameBuffer`` (raw frames).
       Strategy signature: ``(timestamp, frame) -> dict``
    2. **Bus mode** — subscribes to a ``ResultBus`` topic.
       Strategy signature: ``(WorkerResult) -> dict``

    Output is always written to a ``ResultBuffer`` and optionally
    published to a ``ResultBus`` for downstream workers.
    """

    def __init__(
        self,
        strategy: Callable,
        result_buffer: ResultBuffer,
        *,
        name: str = 'worker',
        # Frame mode (mutually exclusive with bus subscription)
        raw_buffer: Optional[SharedFrameBuffer] = None,
        # Bus mode
        bus: Optional[ResultBus] = None,
        subscribe_to: Optional[str] = None,
        # Optional: publish own results to a bus
        publish_to_bus: Optional[ResultBus] = None,
        # Lifecycle hooks
        on_start: Optional[Callable] = None,
        on_stop: Optional[Callable] = None,
    ):
        self.strategy = strategy
        self.result_buffer = result_buffer
        self.name = name
        self.raw_buffer = raw_buffer
        self.running: bool = True

        # Bus subscription setup
        self._subscription_queue: Optional[queue.Queue] = None
        if bus is not None and subscribe_to is not None:
            self._subscription_queue = bus.subscribe(subscribe_to)

        # Publishing setup
        self._publish_bus = publish_to_bus

        # Lifecycle hooks
        self._on_start = on_start
        self._on_stop = on_stop

    def run(self):
        """Main loop — reads input, calls strategy, writes output."""
        if self._on_start is not None:
            self._on_start()

        while self.running:
            if self.raw_buffer is not None:
                # Frame mode
                item = self.raw_buffer.read_blocking(timeout=0.05)
                if item is None:
                    continue
                timestamp, frame = item
                result_data = self.strategy(timestamp, frame)
            elif self._subscription_queue is not None:
                # Bus mode
                try:
                    msg = self._subscription_queue.get(timeout=0.05)
                except queue.Empty:
                    continue
                result_data = self.strategy(msg)
                timestamp = msg.timestamp
            else:
                # No input source — sleep to prevent busy loop
                time.sleep(0.05)
                continue

            if result_data is not None:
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


class RecordWorker:
    """Reads from record_buffer, writes frames via FFMPEG subprocess (GPU-accelerated)."""
    def __init__(self, record_buffer: SharedFrameBuffer):
        self.record_buffer = record_buffer
        self.running: bool = True
        self._ffmpeg_process: Optional[subprocess.Popen] = None
        self._frame_size = None

    def initialize_writer(self, filepath, fps, frame_size, encoder='h264_nvenc'):
        self._frame_size = frame_size
        width, height = frame_size
        
        # Build ffmpeg command
        cmd = [
            'ffmpeg',
            '-y', # Overwrite
            '-f', 'rawvideo',
            '-vcodec', 'rawvideo',
            '-s', f'{width}x{height}',
            '-pix_fmt', 'gray', # Mono camera
            '-r', str(fps),
            '-i', '-', # Read from stdin
            '-c:v', encoder,
            '-pix_fmt', 'yuv420p', # For compatibility
            filepath
        ]
        
        try:
            # We want to see output to stderr for debugging ffmpeg issues
            self._ffmpeg_process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except Exception as e:
            print(f"Failed to start ffmpeg with {encoder}: {e}")
            cmd[cmd.index(encoder)] = 'libx264'
            try:
                self._ffmpeg_process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            except Exception as e:
                print(f"Failed to start ffmpeg fallback: {e}")
                self._ffmpeg_process = None

    def release_writer(self):
        if self._ffmpeg_process is not None:
            if self._ffmpeg_process.stdin:
                self._ffmpeg_process.stdin.close()
            self._ffmpeg_process.wait()
            self._ffmpeg_process = None

    def run(self):
        while self.running:
            item = self.record_buffer.read_blocking(timeout=0.05)
            if item is None:
                continue
            timestamp, frame = item
            if self._ffmpeg_process is not None and self._ffmpeg_process.stdin is not None:
                try:
                    self._ffmpeg_process.stdin.write(frame.tobytes())
                except Exception as e:
                    print(f"Error writing to ffmpeg: {e}")
                    # stop recording if writing fails?
                    pass

    def stop(self):
        self.running = False
        self.release_writer()

```

- **`ContourTracker`** — extracted from the old `ProcessWorker`. Self-contained callable strategy with `__call__(timestamp, frame) -> dict`. Owns all mask and threshold logic.
- **`ProcessWorker`** — now a generic worker class with two input modes:
  - *Frame mode*: reads from `SharedFrameBuffer`, calls `strategy(timestamp, frame)`
  - *Bus mode*: subscribes to `ResultBus`, calls `strategy(WorkerResult)`
- Supports optional `on_start`/`on_stop` lifecycle hooks and `publish_to_bus` for downstream fan-out

#### [sharedbuffer.py](file:///home/jaralab/src/phonotaxis/phonotaxis/sharedbuffer.py)

```diff:sharedbuffer.py
import threading
import numpy as np
from typing import Optional, Tuple

class SharedFrameBuffer:
    """
    SPSC ring buffer for numpy frames.
    
    Designed for Cython conversion: all attributes are typed,
    no Qt dependencies, uses threading.Event for signaling.
    """
    def __init__(self, capacity: int, frame_shape: tuple, dtype=np.uint8):
        self._capacity = capacity
        # allocate buffer
        self._buffer = np.zeros((capacity, *frame_shape), dtype=dtype)
        self._timestamps = np.zeros(capacity, dtype=np.float64)
        
        self._write_idx = 0
        self._read_idx = 0
        self._items_available = 0
        
        self._lock = threading.Lock()
        self._event = threading.Event()
        
    def try_write(self, timestamp: float, frame: np.ndarray) -> bool:
        """Non-blocking write. Overwrites if full."""
        with self._lock:
            self._buffer[self._write_idx] = frame
            self._timestamps[self._write_idx] = timestamp
            
            self._write_idx = (self._write_idx + 1) % self._capacity
            
            if self._items_available < self._capacity:
                self._items_available += 1
            else:
                self._read_idx = (self._read_idx + 1) % self._capacity
                
            self._event.set()
        return True

    def try_read(self) -> Optional[Tuple[float, np.ndarray]]:
        """Non-blocking read. Returns None if buffer is empty."""
        with self._lock:
            if self._items_available == 0:
                return None
            
            frame = self._buffer[self._read_idx].copy()
            timestamp = self._timestamps[self._read_idx]
            
            self._read_idx = (self._read_idx + 1) % self._capacity
            self._items_available -= 1
            
            if self._items_available == 0:
                self._event.clear()
                
            return timestamp, frame

    def read_blocking(self, timeout: float = 0.1) -> Optional[Tuple[float, np.ndarray]]:
        """Blocking read with timeout, uses threading.Event."""
        if self._event.wait(timeout):
            return self.try_read()
        return None

class ResultBuffer:
    """
    Lock-protected buffer for a ProcessWorker to pass results back to the coordinator.
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._result = None
        
    def try_write_result(self, timestamp, processed_frame, points, contour):
        with self._lock:
            self._result = (timestamp, processed_frame, points, contour)
            
    def try_read_result(self):
        with self._lock:
            res = self._result
            self._result = None
            return res
===
import threading
import numpy as np
from typing import Optional, Tuple
from .resultbus import WorkerResult

class SharedFrameBuffer:
    """
    SPSC ring buffer for numpy frames.
    
    Designed for Cython conversion: all attributes are typed,
    no Qt dependencies, uses threading.Event for signaling.
    """
    def __init__(self, capacity: int, frame_shape: tuple, dtype=np.uint8):
        self._capacity = capacity
        # allocate buffer
        self._buffer = np.zeros((capacity, *frame_shape), dtype=dtype)
        self._timestamps = np.zeros(capacity, dtype=np.float64)
        
        self._write_idx = 0
        self._read_idx = 0
        self._items_available = 0
        
        self._lock = threading.Lock()
        self._event = threading.Event()
        
    def try_write(self, timestamp: float, frame: np.ndarray) -> bool:
        """Non-blocking write. Overwrites if full."""
        with self._lock:
            self._buffer[self._write_idx] = frame
            self._timestamps[self._write_idx] = timestamp
            
            self._write_idx = (self._write_idx + 1) % self._capacity
            
            if self._items_available < self._capacity:
                self._items_available += 1
            else:
                self._read_idx = (self._read_idx + 1) % self._capacity
                
            self._event.set()
        return True

    def try_read(self) -> Optional[Tuple[float, np.ndarray]]:
        """Non-blocking read. Returns None if buffer is empty."""
        with self._lock:
            if self._items_available == 0:
                return None
            
            frame = self._buffer[self._read_idx].copy()
            timestamp = self._timestamps[self._read_idx]
            
            self._read_idx = (self._read_idx + 1) % self._capacity
            self._items_available -= 1
            
            if self._items_available == 0:
                self._event.clear()
                
            return timestamp, frame

    def read_blocking(self, timeout: float = 0.1) -> Optional[Tuple[float, np.ndarray]]:
        """Blocking read with timeout, uses threading.Event."""
        if self._event.wait(timeout):
            return self.try_read()
        return None

class ResultBuffer:
    """
    Lock-protected buffer for a ProcessWorker to pass results back
    to the coordinator.  Stores ``WorkerResult`` objects.
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._result: Optional[WorkerResult] = None
        
    def try_write_result(self, result: WorkerResult):
        """Write a ``WorkerResult`` into the buffer (overwrites previous)."""
        with self._lock:
            self._result = result
            
    def try_read_result(self) -> Optional[WorkerResult]:
        """Non-blocking read.  Returns ``None`` if buffer is empty."""
        with self._lock:
            res = self._result
            self._result = None
            return res
```

- `ResultBuffer` now stores `WorkerResult` objects instead of hardcoded 4-tuples

#### [videomodule.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videomodule.py)

```diff:videomodule.py
"""
Record video and trigger events from video.
"""

import sys
import os
import time
import cv2
import numpy as np
from typing import Dict, List, Optional, Tuple
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtCore import QThread, pyqtSignal, Qt, QObject
import threading
from .sharedbuffer import SharedFrameBuffer, ResultBuffer
from .videoworkers import CaptureWorker, ProcessWorker, RecordWorker

# --- Configuration ---
#FOURCC_CODEC = cv2.VideoWriter_fourcc(*'XVID')  # Codec for AVI files. 'MP4V' for .mp4
FOURCC_CODEC = cv2.VideoWriter_fourcc(*'MP4V')  # Codec for AVI files. 'MP4V' for .mp4
RECORDING_FPS = 60  # Desired FPS for the output video. Can be adjusted or derived from camera.
DEFAULT_BLACK_THRESHOLD = 128  # Trigger sound when average pixel intensity is less than this
DEFAULT_MINIMUM_AREA = 4000  # Minimum area of the largest contour to consider it significant

class VideoThread(QThread):
    """
    A QThread subclass for handling video capture and processing in a separate thread.
    This prevents the GUI from freezing during video operations.

    Signals:
        camera_error_signal (str): Emitted when there is an error with the camera.
        frame_processed (float, np.ndarray, tuple): Emits the timestamp, processed frame,
                                                    and (x,y) of points of interest.
    """
    #new_frame_signal = pyqtSignal(np.ndarray)
    camera_error_signal = pyqtSignal(str)
    frame_processed = pyqtSignal(float, np.ndarray, tuple, object) # Emits timestamp, frame, points, and contour

    def __init__(self, camera_index=0, mode='grayscale', tracking=False, debug=False):
        """
        Args:
            camera_index (int): Index of the camera to use.
            mode (str): Type of image emitted: ['grayscale', 'binary']
                        Note that this does not affect the saved video.
            tracking (bool): Whether to track the largest dark object in the video.
            debug (bool): If True, prints debug information to console.
        """
        super().__init__()
        self.camera_index = camera_index
        self._run_flag = True
        self.cap = None
        self.out = None # Initialize video writer to None
        self.fps = None
        self._mode = mode
        self.tracking = tracking
        self.recording_status = False  # Whether video recording is active
        self.filepath = None  # Path to save the video output, if any
        self.threshold = DEFAULT_BLACK_THRESHOLD  # Default threshold for detecting dark objects
        self.minarea = DEFAULT_MINIMUM_AREA  # Default minimum area of object to track

        # Store tracking
        self.timestamps = []
        self.points = []  # List where each element is a list of (x,y) coordinates for one point across time

        self.debug = debug
        self.initialize_camera()
        
        # Setup buffers and workers
        if self.cap and self.cap.isOpened():
            frame_width = int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            frame_height = int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            frame_shape = (frame_height, frame_width)
            
            # Create buffers
            self.raw_buffer = SharedFrameBuffer(capacity=8, frame_shape=frame_shape, dtype=np.uint8)
            self.result_buffer = ResultBuffer()
            self.record_buffer = SharedFrameBuffer(capacity=30, frame_shape=frame_shape, dtype=np.uint8)
            
            self.process_workers = []
            
            # Setup primary worker
            primary_worker = ProcessWorker(self.raw_buffer, self.result_buffer, 
                                           self.threshold, self.minarea, tracking=self.tracking)
            primary_worker.mode = self._mode
            self.process_workers.append(primary_worker)
            
            # Setup capture and record workers
            self.capture_worker = CaptureWorker(self.cap, [self.raw_buffer], self.record_buffer)
            self.record_worker = RecordWorker(self.record_buffer)
        
        # We will keep track of threads here
        self._capture_thread = None
        self._process_threads = []
        self._record_thread = None

    @property
    def mask_coords(self):
        if hasattr(self, 'process_workers') and self.process_workers:
            return self.process_workers[0].mask_coords
        return None

    @property
    def mask_enabled(self):
        if hasattr(self, 'process_workers') and self.process_workers:
            return self.process_workers[0].mask_enabled
        return False

    def set_threshold(self, threshold):
        self.threshold = threshold
        if hasattr(self, 'process_workers') and self.process_workers:
            self.process_workers[0].threshold = threshold
        
    def set_minarea(self, minarea):
        self.minarea = minarea
        if hasattr(self, 'process_workers') and self.process_workers:
            self.process_workers[0].minarea = minarea

    def set_circular_mask(self, coords):
        if len(coords) != 3:
            raise ValueError("Circular mask requires exactly 3 coordinates: [center_x, center_y, radius]")
        if hasattr(self, 'process_workers') and self.process_workers:
            self.process_workers[0].set_circular_mask(coords)
        if self.debug:
            center_x, center_y, radius = coords
            print(f"Circular MASK set: center ({center_x}, {center_y}), radius {radius}")

    def set_rectangular_mask(self, coords):
        if len(coords) != 4:
            raise ValueError("Rectangular mask requires exactly 4 coordinates: [x1, y1, x2, y2]")
        if hasattr(self, 'process_workers') and self.process_workers:
            self.process_workers[0].set_rectangular_mask(coords)
        if self.debug:
            x1, y1, x2, y2 = coords
            print(f"Rectangular MASK set: ({x1}, {y1}) to ({x2}, {y2})")

    def set_rectangular_mask_from_center(self, center_x, center_y, width, height):
        half_width = width // 2
        half_height = height // 2
        x1 = max(0, center_x - half_width)
        y1 = max(0, center_y - half_height)
        x2 = center_x + half_width
        y2 = center_y + half_height
        self.set_rectangular_mask([x1, y1, x2, y2])

    def disable_mask(self):
        if hasattr(self, 'process_workers') and self.process_workers:
            self.process_workers[0].disable_mask()
        if self.debug:
            print("MASK masking disabled")

    def get_mask(self):
        if not hasattr(self, 'process_workers') or not self.process_workers:
            return None
        pw = self.process_workers[0]
        if not pw.mask_enabled or pw.mask_coords is None:
            return None
        
        if len(pw.mask_coords) == 3:
            center_x, center_y, radius = pw.mask_coords
            return {
                'type': 'circular',
                'coords': pw.mask_coords,
                'center_x': center_x,
                'center_y': center_y,
                'radius': radius,
                'enabled': pw.mask_enabled
            }
        elif len(pw.mask_coords) == 4:
            x1, y1, x2, y2 = pw.mask_coords
            return {
                'type': 'rectangular',
                'coords': pw.mask_coords,
                'x1': x1,
                'y1': y1,
                'x2': x2,
                'y2': y2,
                'enabled': pw.mask_enabled
            }
        else:
            return None

    @property
    def mode(self):
        if hasattr(self, 'process_workers') and self.process_workers:
            return self.process_workers[0].mode
        return self._mode
        
    @mode.setter
    def mode(self, mode_val):
        if mode_val not in ['grayscale', 'binary']:
            raise ValueError("Mode must be 'grayscale' or 'binary'.")
        self._mode = mode_val
        if hasattr(self, 'process_workers') and self.process_workers:
            self.process_workers[0].mode = mode_val

    def set_mode(self, mode_val):
        self.mode = mode_val
            
    def add_process_worker(self, worker):
        """Registers an additional ProcessWorker subclass for parallel analysis."""
        self.process_workers.append(worker)
        if hasattr(self, 'capture_worker'):
            self.capture_worker.process_buffers.append(worker.raw_buffer)

    def store_tracking_data(self, timestamp, points):
        """
        Appends timestamp and points to the tracking lists whenever tracking is enabled.
        
        Tracking data is stored independently of video recording, allowing you to
        save tracking data without necessarily saving the raw video file.
        
        Args:
            timestamp (float): The timestamp of the frame.
            points (tuple): The points of interest detected in the frame.
        """
        if self.tracking:
            self.timestamps.append(timestamp)
            
            # Ensure we have enough point lists for all detected points
            while len(self.points) < len(points):
                self.points.append([])
            
            # Append coordinates to each point's list
            for i, point in enumerate(points):
                self.points[i].append(point)
                
    def initialize_camera(self):
        self.cap = cv2.VideoCapture(self.camera_index)
        if not self.cap.isOpened():
            self.camera_error_signal.emit(f"Could not open camera at index {self.camera_index}. " +
                                          "Please check if the camera is connected and not " +
                                          "in use by another application.")
            self._run_flag = False
            return

    def start_recording(self, filepath=None):
        """
        Starts the video recording. This should be called after setting the output file.
        """
        if filepath is not None:
            self.filepath = filepath
            self.initialize_video_writer(self.filepath)
            self.recording_status = True
            if hasattr(self, 'capture_worker'):
                self.capture_worker.recording = True
            print(f"Video recording started: {self.filepath}")
        else:
            print("Video recording not started: No output file set or writer not initialized.")
        
    def stop_recording(self):
        """
        Stops the video recording and releases the video writer.
        """
        self.recording_status = False
        if hasattr(self, 'capture_worker'):
            self.capture_worker.recording = False
        print("Video recording stopped.")
            
    def initialize_video_writer(self, filepath):
        # Create the directory if it does not exist
        self.filepath = filepath
        dir_path = os.path.dirname(self.filepath)
        if not os.path.exists(dir_path):
            os.makedirs(dir_path)

        # Get video properties for saving
        frame_width = int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        frame_height = int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        
        self.fps = self.cap.get(cv2.CAP_PROP_FPS)
        if self.fps <= 0:
            self.fps = RECORDING_FPS

        # Initialize FFMPEG VideoWriter
        if hasattr(self, 'record_worker'):
            try:
                self.record_worker.initialize_writer(self.filepath, self.fps, (frame_width, frame_height))
                print(f"Recording video to {self.filepath} at {self.fps} FPS, " +
                      f"resolution {frame_width}x{frame_height} via FFMPEG")
            except Exception as e:
                self.camera_error_signal.emit(f"Error initializing video writer: {e}")
                self._run_flag = False
                return
        
    def run(self):
        """
        Main loop for the thread. Coordinates workers, drains result buffers,
        and emits signals for display.
        """
        if not hasattr(self, 'capture_worker'):
            return

        # Calculate proper frame interval based on desired FPS
        self.fps = self.cap.get(cv2.CAP_PROP_FPS)
        if self.fps <= 0:  # If FPS is not set or invalid, use a default value
            self.fps = RECORDING_FPS
            print('Warning: The camera did not return a valid FPS. ')
            print('The FPS of the video file will not be accurate. Using default FPS:', self.fps)
        else:
            print('Camera reported FPS:', self.fps)

        # Start worker threads
        self._capture_thread = threading.Thread(target=self.capture_worker.run, daemon=True)
        self._process_threads = []
        for worker in self.process_workers:
            t = threading.Thread(target=worker.run, daemon=True)
            self._process_threads.append(t)
        self._record_thread = threading.Thread(target=self.record_worker.run, daemon=True)
        
        self._capture_thread.start()
        for t in self._process_threads:
            t.start()
        self._record_thread.start()
        
        # Drain results from ALL process workers and emit Qt signals
        while self._run_flag:
            got_result = False
            for worker in self.process_workers:
                result = worker.result_buffer.try_read_result()
                if result is not None:
                    timestamp, processed_frame, points, contour = result
                    self.store_tracking_data(timestamp, points)
                    self.frame_processed.emit(timestamp, processed_frame, points, contour)
                    got_result = True
            if not got_result:
                QThread.msleep(1)
        
        # Shutdown workers
        self.capture_worker.stop()
        for worker in self.process_workers:
            worker.stop()
        self.record_worker.stop()
        
        if self._capture_thread.is_alive():
            self._capture_thread.join(timeout=2.0)
        for t in self._process_threads:
            if t.is_alive():
                t.join(timeout=2.0)
        if self._record_thread.is_alive():
            self._record_thread.join(timeout=2.0)
        
        if self.cap:
            self.cap.release()
        print("Video thread stopped and resources released.")
    
    def append_to_file(self, h5file):
        """
        Save tracking data (timestamps and centroid positions) to an HDF5 file.
        
        Creates a '/video_tracking' group in the HDF5 file and saves:
        - 'timestamps': array of frame timestamps (float)
        - 'centroid_x': array of x-coordinates of tracked centroids (int)
        - 'centroid_y': array of y-coordinates of tracked centroids (int)
        
        Tracking data is collected whenever tracking is enabled (tracking=True),
        independently of whether video recording is active. This allows you to
        save tracking data without necessarily saving the raw video file.
        
        Args:
            h5file: Open HDF5 file handle (from h5py)
            
        Returns:
            HDF5 group object containing the tracking datasets
            
        Raises:
            UserWarning: If no tracking data has been collected
            RuntimeError: If there's an error creating the HDF5 group or datasets
        """
        if len(self.timestamps) == 0:
            raise UserWarning('No tracking data found. Make sure tracking was enabled (tracking=True).')
        
        try:
            tracking_group = h5file.create_group('/videoTracking')
            
            # Save timestamps
            tracking_group.create_dataset('timestamps', data=np.array(self.timestamps))
            
            # Save centroid coordinates
            # self.points is a list of lists, where each element is a list of (x,y) tuples for one point
            # For the typical case of tracking one object, we have self.points[0] = [(x1,y1), (x2,y2), ...]
            if len(self.points) > 0 and len(self.points[0]) > 0:
                # Extract x and y coordinates from the first tracked point
                centroid_x = np.array([point[0] for point in self.points[0]])
                centroid_y = np.array([point[1] for point in self.points[0]])
                
                tracking_group.create_dataset('centroid_x', data=centroid_x)
                tracking_group.create_dataset('centroid_y', data=centroid_y)
            else:
                # No points tracked, create empty datasets
                tracking_group.create_dataset('centroid_x', data=np.array([]))
                tracking_group.create_dataset('centroid_y', data=np.array([]))
            
            return tracking_group
            
        except Exception as e:
            raise RuntimeError(f'Error saving video tracking data to file: {str(e)}')
        
    def stop(self):
        """Stops the video capture thread gracefully."""
        self._run_flag = False
        self.wait()


class VideoInterface(QObject):
    """
    Interface between video events and state machine.
    
    This class manages the connection between video-based events (e.g., ROI entry/exit,
    zone crossings) and state machine events, providing:
    
    - Event mapping: translates video detections to state machine events
    - Zone monitoring: tracks when tracked objects enter/exit defined zones
    - Named access: uses human-readable names for zones
    - Flexible configuration: supports multiple zones with different shapes
    
    The interface creates a consistent event structure:
    - Input events: '{zone_name}in' (object entered zone)
                   '{zone_name}out' (object exited zone)
    
    Zone types supported:
    - Circular zones: defined by (center_x, center_y, radius)
    - Rectangular zones: defined by (x1, y1, x2, y2) or center + dimensions
    
    Usage:
        interface = VideoInterface(
            video_thread=video_thread,
            zones={'init_zone': ('circular', (320, 240, 40))}
        )
        interface.connect_state_machine(state_machine)
        video_thread.frame_processed.connect(interface.on_frame_processed)
    
    The interface monitors the video thread's frame_processed signal and generates
    state machine events when tracked objects cross zone boundaries.
    """
    
    def __init__(self,
                 video_thread: VideoThread,
                 zones: Optional[Dict[str, Tuple[str, tuple]]] = None,
                 event_offset: int = 0,
                 debug: bool = False,
                 parent: Optional[QObject] = None):
        """
        Initialize the video interface.
        
        Args:
            video_thread: VideoThread instance to monitor for video events
            zones: Dictionary mapping zone names to zone specifications.
                  Each zone is specified as: (zone_type, coordinates)
                  - For circular zones: ('circular', (center_x, center_y, radius))
                  - For rectangular zones: ('rectangular', (x1, y1, x2, y2))
                  Example: {'init_zone': ('circular', (320, 240, 40)),
                           'left_port': ('rectangular', (100, 100, 200, 300))}
            event_offset: Starting index for event numbering (default 0).
                         Use this when combining with other input sources to avoid
                         event index collisions.
            debug: Enable debug output
            parent: Parent QObject
        """
        super().__init__(parent)
        
        self.video_thread = video_thread
        self.debug = debug
        
        # Initialize zones and tracking state
        self.zones = {}
        self.previous_zone_states = {}  # Initialize before adding zones
        
        # State machine reference
        self.state_machine = None
        self.event_mapping: Dict[str, int] = {}
        
        # Add zones if provided
        if zones is not None:
            for zone_name, (zone_type, coords) in zones.items():
                self.add_zone(zone_name, zone_type, coords)
        
        # Create event mapping: each zone gets 'in' and 'out' events
        self.events = {}
        event_index = event_offset  # Start from the provided offset
        for zone_name in self.zones.keys():
            self.events[f'{zone_name}in'] = event_index
            event_index += 1
            self.events[f'{zone_name}out'] = event_index
            event_index += 1
        
        # Connect to video thread's frame_processed signal
        if self.video_thread is not None:
            self.video_thread.frame_processed.connect(self.on_frame_processed)
            
        if self.debug:
            print(f"VideoInterface initialized with {len(self.zones)} zones")
            print(f"Events: {self.events}")
    
    def add_zone(self, zone_name: str, zone_type: str, coords: tuple):
        """
        Add a zone for monitoring.
        
        Args:
            zone_name: Name of the zone (e.g., 'init_zone', 'left_port')
            zone_type: Type of zone ('circular' or 'rectangular')
            coords: Coordinates defining the zone
                   - For circular: (center_x, center_y, radius)
                   - For rectangular: (x1, y1, x2, y2)
        
        Raises:
            ValueError: If zone_type is invalid or coordinates are malformed
        """
        if zone_type not in ['circular', 'rectangular']:
            raise ValueError(f"Invalid zone type '{zone_type}'. Must be 'circular' or 'rectangular'")
        
        if zone_type == 'circular':
            if len(coords) != 3:
                raise ValueError(f"Circular zone requires 3 coordinates (center_x, center_y, radius), got {len(coords)}")
        elif zone_type == 'rectangular':
            if len(coords) != 4:
                raise ValueError(f"Rectangular zone requires 4 coordinates (x1, y1, x2, y2), got {len(coords)}")
        
        self.zones[zone_name] = {
            'type': zone_type,
            'coords': coords
        }
        
        # Initialize previous state
        if zone_name not in self.previous_zone_states:
            self.previous_zone_states[zone_name] = False
        
        if self.debug:
            print(f"Added {zone_type} zone '{zone_name}' with coords {coords}")
    
    def remove_zone(self, zone_name: str):
        """
        Remove a zone from monitoring.
        
        Args:
            zone_name: Name of the zone to remove
        """
        if zone_name in self.zones:
            del self.zones[zone_name]
            del self.previous_zone_states[zone_name]
            if self.debug:
                print(f"Removed zone '{zone_name}'")
    
    def get_events(self) -> Dict[str, int]:
        """
        Get the event mapping created by this interface.
        
        Returns:
            Dictionary mapping event names to sequential indices.
            Each zone creates two events: '{zone}in' and '{zone}out'.
        """
        return self.events.copy()
    
    def connect_state_machine(self, state_machine):
        """
        Connect the interface to a state machine.
        
        This establishes bidirectional communication where video zone crossings
        trigger state machine events.
        
        Args:
            state_machine: StateMachine instance to connect to
        """
        self.state_machine = state_machine
        self.event_mapping = self.get_events()
        
        if self.debug:
            print(f"Connected to state machine with {len(self.event_mapping)} events")
    
    def disconnect_state_machine(self):
        """Disconnect from the current state machine."""
        self.state_machine = None
        self.event_mapping.clear()
        
        if self.debug:
            print("Disconnected from state machine")
    
    def point_in_zone(self, point: Tuple[int, int], zone_name: str) -> bool:
        """
        Check if a point is inside a zone.
        
        Args:
            point: (x, y) coordinates of the point
            zone_name: Name of the zone to check
        
        Returns:
            True if point is inside the zone, False otherwise
        """
        if zone_name not in self.zones:
            return False
        
        zone = self.zones[zone_name]
        x, y = point
        
        # Handle invalid points (from tracking failures)
        if x < 0 or y < 0:
            return False
        
        if zone['type'] == 'circular':
            center_x, center_y, radius = zone['coords']
            distance = np.sqrt((x - center_x)**2 + (y - center_y)**2)
            return distance <= radius
        
        elif zone['type'] == 'rectangular':
            x1, y1, x2, y2 = zone['coords']
            return x1 <= x <= x2 and y1 <= y <= y2
        
        return False
    
    def on_frame_processed(self, timestamp: float, frame: np.ndarray, points: Tuple):
        """
        Handle frame processed signal from video thread.
        
        This is the main callback that checks for zone crossings and generates
        state machine events. Called automatically when connected to video thread.
        
        Args:
            timestamp: Frame timestamp
            frame: Processed video frame (not used, but kept for signal compatibility)
            points: Tuple of tracked points, typically (centroid,)
        
        Note that the signal may have additional parameters not used here.
        """
        if not self.state_machine or not self.state_machine.is_active:
            return
        
        # Only process if we have valid tracking data
        if not points or len(points) == 0:
            return
        
        # Get the first tracked point (typically the centroid)
        tracked_point = points[0]
        
        # Check each zone for entry/exit
        for zone_name in self.zones.keys():
            is_in_zone = self.point_in_zone(tracked_point, zone_name)
            was_in_zone = self.previous_zone_states[zone_name]
            
            # Detect rising edge (entered zone)
            if is_in_zone and not was_in_zone:
                event_name = f'{zone_name}in'
                if event_name in self.event_mapping:
                    event_index = self.event_mapping[event_name]
                    if self.debug:
                        print(f"Zone entry detected: {zone_name} at {tracked_point}, triggering event {event_index}")
                    self.state_machine.process_input(event_index)
            
            # Detect falling edge (exited zone)
            elif not is_in_zone and was_in_zone:
                event_name = f'{zone_name}out'
                if event_name in self.event_mapping:
                    event_index = self.event_mapping[event_name]
                    if self.debug:
                        print(f"Zone exit detected: {zone_name} at {tracked_point}, triggering event {event_index}")
                    self.state_machine.process_input(event_index)
            
            # Update previous state
            self.previous_zone_states[zone_name] = is_in_zone
    
    def get_zone_info(self, zone_name: str) -> Optional[Dict]:
        """
        Get information about a specific zone.
        
        Args:
            zone_name: Name of the zone
        
        Returns:
            Dictionary with zone information or None if zone doesn't exist
        """
        return self.zones.get(zone_name)
    
    def get_all_zones(self) -> Dict[str, Dict]:
        """
        Get information about all zones.
        
        Returns:
            Dictionary mapping zone names to zone information
        """
        return self.zones.copy()
    
    def is_point_in_any_zone(self, point: Tuple[int, int]) -> List[str]:
        """
        Check which zones contain a given point.
        
        Args:
            point: (x, y) coordinates to check
        
        Returns:
            List of zone names that contain the point
        """
        zones_containing_point = []
        for zone_name in self.zones.keys():
            if self.point_in_zone(point, zone_name):
                zones_containing_point.append(zone_name)
        return zones_containing_point


# -- For testing purposes --
class VideoThreadBlackDetect(VideoThread):
    """
    A specialized video thread that detects black screens and triggers a signal.
    Inherits from VideoThread to reuse camera handling and video processing.
    """
    black_screen_detected_signal = pyqtSignal()
    
    def __init__(self, camera_index=0, save_to=None, threshold=DEFAULT_BLACK_THRESHOLD):
        super().__init__(camera_index, save_to)
        self.black_threshold = threshold

    def process_frame(self, frame):
        # Check if the screen is mostly black
        avg_intensity = np.mean(frame)
        if avg_intensity < self.black_threshold:
            self.black_screen_detected_signal.emit()
        return (frame, (), None)  # Return the frame, empty points tuple, and no contour


def count_video_frames(video_path):
    """
    Manually count frames by reading through the entire video.
    This is slower but works with any video format.
    """
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return 0
    
    frame_count = 0
    while True:
        ret, _ = cap.read()
        if not ret:
            break
        frame_count += 1
    
    cap.release()
    return frame_count
===
"""
Record video and trigger events from video.
"""

import sys
import os
import time
import cv2
import numpy as np
from typing import Dict, List, Optional, Tuple
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtCore import QThread, pyqtSignal, Qt, QObject
import threading
from .sharedbuffer import SharedFrameBuffer, ResultBuffer
from .videoworkers import CaptureWorker, ProcessWorker, RecordWorker, ContourTracker
from .resultbus import ResultBus, WorkerResult

# --- Configuration ---
#FOURCC_CODEC = cv2.VideoWriter_fourcc(*'XVID')  # Codec for AVI files. 'MP4V' for .mp4
FOURCC_CODEC = cv2.VideoWriter_fourcc(*'MP4V')  # Codec for AVI files. 'MP4V' for .mp4
RECORDING_FPS = 60  # Desired FPS for the output video. Can be adjusted or derived from camera.
DEFAULT_BLACK_THRESHOLD = 128  # Trigger sound when average pixel intensity is less than this
DEFAULT_MINIMUM_AREA = 4000  # Minimum area of the largest contour to consider it significant

class VideoThread(QThread):
    """
    A QThread subclass for handling video capture and processing in a separate thread.
    This prevents the GUI from freezing during video operations.

    Signals:
        camera_error_signal (str): Emitted when there is an error with the camera.
        frame_processed (float, np.ndarray, tuple): Emits the timestamp, processed frame,
                                                    and (x,y) of points of interest.
    """
    #new_frame_signal = pyqtSignal(np.ndarray)
    camera_error_signal = pyqtSignal(str)
    frame_processed = pyqtSignal(float, np.ndarray, tuple, object) # Emits timestamp, frame, points, and contour

    def __init__(self, camera_index=0, mode='grayscale', tracking=False, debug=False):
        """
        Args:
            camera_index (int): Index of the camera to use.
            mode (str): Type of image emitted: ['grayscale', 'binary']
                        Note that this does not affect the saved video.
            tracking (bool): Whether to track the largest dark object in the video.
            debug (bool): If True, prints debug information to console.
        """
        super().__init__()
        self.camera_index = camera_index
        self._run_flag = True
        self.cap = None
        self.out = None # Initialize video writer to None
        self.fps = None
        self._mode = mode
        self.tracking = tracking
        self.recording_status = False  # Whether video recording is active
        self.filepath = None  # Path to save the video output, if any
        self.threshold = DEFAULT_BLACK_THRESHOLD  # Default threshold for detecting dark objects
        self.minarea = DEFAULT_MINIMUM_AREA  # Default minimum area of object to track

        # Store tracking
        self.timestamps = []
        self.points = []  # List where each element is a list of (x,y) coordinates for one point across time

        self.debug = debug
        self.initialize_camera()
        
        # Setup buffers and workers
        if self.cap and self.cap.isOpened():
            frame_width = int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            frame_height = int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            frame_shape = (frame_height, frame_width)
            
            # Create buffers
            self.raw_buffer = SharedFrameBuffer(capacity=8, frame_shape=frame_shape, dtype=np.uint8)
            self.result_buffer = ResultBuffer()
            self.record_buffer = SharedFrameBuffer(capacity=30, frame_shape=frame_shape, dtype=np.uint8)
            
            # Create inter-worker communication bus
            self.result_bus = ResultBus()
            
            self.process_workers = []
            
            # Setup contour-tracking strategy and primary worker
            self.contour_tracker = ContourTracker(
                self.threshold, self.minarea, tracking=self.tracking
            )
            self.contour_tracker.mode = self._mode
            
            primary_worker = ProcessWorker(
                strategy=self.contour_tracker,
                result_buffer=self.result_buffer,
                name='contour_tracker',
                raw_buffer=self.raw_buffer,
                publish_to_bus=self.result_bus,
            )
            self.process_workers.append(primary_worker)
            
            # Setup capture and record workers
            self.capture_worker = CaptureWorker(self.cap, [self.raw_buffer], self.record_buffer)
            self.record_worker = RecordWorker(self.record_buffer)
        
        # We will keep track of threads here
        self._capture_thread = None
        self._process_threads = []
        self._record_thread = None

    @property
    def mask_coords(self):
        if hasattr(self, 'contour_tracker'):
            return self.contour_tracker.mask_coords
        return None

    @property
    def mask_enabled(self):
        if hasattr(self, 'contour_tracker'):
            return self.contour_tracker.mask_enabled
        return False

    def set_threshold(self, threshold):
        self.threshold = threshold
        if hasattr(self, 'contour_tracker'):
            self.contour_tracker.threshold = threshold
        
    def set_minarea(self, minarea):
        self.minarea = minarea
        if hasattr(self, 'contour_tracker'):
            self.contour_tracker.minarea = minarea

    def set_circular_mask(self, coords):
        if len(coords) != 3:
            raise ValueError("Circular mask requires exactly 3 coordinates: [center_x, center_y, radius]")
        if hasattr(self, 'contour_tracker'):
            self.contour_tracker.set_circular_mask(coords)
        if self.debug:
            center_x, center_y, radius = coords
            print(f"Circular MASK set: center ({center_x}, {center_y}), radius {radius}")

    def set_rectangular_mask(self, coords):
        if len(coords) != 4:
            raise ValueError("Rectangular mask requires exactly 4 coordinates: [x1, y1, x2, y2]")
        if hasattr(self, 'contour_tracker'):
            self.contour_tracker.set_rectangular_mask(coords)
        if self.debug:
            x1, y1, x2, y2 = coords
            print(f"Rectangular MASK set: ({x1}, {y1}) to ({x2}, {y2})")

    def set_rectangular_mask_from_center(self, center_x, center_y, width, height):
        half_width = width // 2
        half_height = height // 2
        x1 = max(0, center_x - half_width)
        y1 = max(0, center_y - half_height)
        x2 = center_x + half_width
        y2 = center_y + half_height
        self.set_rectangular_mask([x1, y1, x2, y2])

    def disable_mask(self):
        if hasattr(self, 'contour_tracker'):
            self.contour_tracker.disable_mask()
        if self.debug:
            print("MASK masking disabled")

    def get_mask(self):
        if not hasattr(self, 'contour_tracker'):
            return None
        ct = self.contour_tracker
        if not ct.mask_enabled or ct.mask_coords is None:
            return None
        
        if len(ct.mask_coords) == 3:
            center_x, center_y, radius = ct.mask_coords
            return {
                'type': 'circular',
                'coords': ct.mask_coords,
                'center_x': center_x,
                'center_y': center_y,
                'radius': radius,
                'enabled': ct.mask_enabled
            }
        elif len(ct.mask_coords) == 4:
            x1, y1, x2, y2 = ct.mask_coords
            return {
                'type': 'rectangular',
                'coords': ct.mask_coords,
                'x1': x1,
                'y1': y1,
                'x2': x2,
                'y2': y2,
                'enabled': ct.mask_enabled
            }
        else:
            return None

    @property
    def mode(self):
        if hasattr(self, 'contour_tracker'):
            return self.contour_tracker.mode
        return self._mode
        
    @mode.setter
    def mode(self, mode_val):
        if mode_val not in ['grayscale', 'binary']:
            raise ValueError("Mode must be 'grayscale' or 'binary'.")
        self._mode = mode_val
        if hasattr(self, 'contour_tracker'):
            self.contour_tracker.mode = mode_val

    def set_mode(self, mode_val):
        self.mode = mode_val
            
    def add_process_worker(self, worker):
        """Register an additional ProcessWorker for parallel analysis.

        The worker can operate in frame mode (with its own raw_buffer) or
        bus mode (subscribing to another worker's results via the
        ResultBus).  If the worker has a ``raw_buffer``, the capture
        worker is updated to fan out frames to it.
        """
        self.process_workers.append(worker)
        if hasattr(self, 'capture_worker') and worker.raw_buffer is not None:
            self.capture_worker.process_buffers.append(worker.raw_buffer)

    def store_tracking_data(self, timestamp, points):
        """
        Appends timestamp and points to the tracking lists whenever tracking is enabled.
        
        Tracking data is stored independently of video recording, allowing you to
        save tracking data without necessarily saving the raw video file.
        
        Args:
            timestamp (float): The timestamp of the frame.
            points (tuple): The points of interest detected in the frame.
        """
        if self.tracking:
            self.timestamps.append(timestamp)
            
            # Ensure we have enough point lists for all detected points
            while len(self.points) < len(points):
                self.points.append([])
            
            # Append coordinates to each point's list
            for i, point in enumerate(points):
                self.points[i].append(point)
                
    def initialize_camera(self):
        self.cap = cv2.VideoCapture(self.camera_index)
        if not self.cap.isOpened():
            self.camera_error_signal.emit(f"Could not open camera at index {self.camera_index}. " +
                                          "Please check if the camera is connected and not " +
                                          "in use by another application.")
            self._run_flag = False
            return

    def start_recording(self, filepath=None):
        """
        Starts the video recording. This should be called after setting the output file.
        """
        if filepath is not None:
            self.filepath = filepath
            self.initialize_video_writer(self.filepath)
            self.recording_status = True
            if hasattr(self, 'capture_worker'):
                self.capture_worker.recording = True
            print(f"Video recording started: {self.filepath}")
        else:
            print("Video recording not started: No output file set or writer not initialized.")
        
    def stop_recording(self):
        """
        Stops the video recording and releases the video writer.
        """
        self.recording_status = False
        if hasattr(self, 'capture_worker'):
            self.capture_worker.recording = False
        print("Video recording stopped.")
            
    def initialize_video_writer(self, filepath):
        # Create the directory if it does not exist
        self.filepath = filepath
        dir_path = os.path.dirname(self.filepath)
        if not os.path.exists(dir_path):
            os.makedirs(dir_path)

        # Get video properties for saving
        frame_width = int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        frame_height = int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        
        self.fps = self.cap.get(cv2.CAP_PROP_FPS)
        if self.fps <= 0:
            self.fps = RECORDING_FPS

        # Initialize FFMPEG VideoWriter
        if hasattr(self, 'record_worker'):
            try:
                self.record_worker.initialize_writer(self.filepath, self.fps, (frame_width, frame_height))
                print(f"Recording video to {self.filepath} at {self.fps} FPS, " +
                      f"resolution {frame_width}x{frame_height} via FFMPEG")
            except Exception as e:
                self.camera_error_signal.emit(f"Error initializing video writer: {e}")
                self._run_flag = False
                return
        
    def run(self):
        """
        Main loop for the thread. Coordinates workers, drains result buffers,
        and emits signals for display.
        """
        if not hasattr(self, 'capture_worker'):
            return

        # Calculate proper frame interval based on desired FPS
        self.fps = self.cap.get(cv2.CAP_PROP_FPS)
        if self.fps <= 0:  # If FPS is not set or invalid, use a default value
            self.fps = RECORDING_FPS
            print('Warning: The camera did not return a valid FPS. ')
            print('The FPS of the video file will not be accurate. Using default FPS:', self.fps)
        else:
            print('Camera reported FPS:', self.fps)

        # Start worker threads
        self._capture_thread = threading.Thread(target=self.capture_worker.run, daemon=True)
        self._process_threads = []
        for worker in self.process_workers:
            t = threading.Thread(target=worker.run, daemon=True)
            self._process_threads.append(t)
        self._record_thread = threading.Thread(target=self.record_worker.run, daemon=True)
        
        self._capture_thread.start()
        for t in self._process_threads:
            t.start()
        self._record_thread.start()
        
        # Drain results from ALL process workers and emit Qt signals
        while self._run_flag:
            got_result = False
            for worker in self.process_workers:
                result = worker.result_buffer.try_read_result()
                if result is not None:
                    data = result.data
                    timestamp = result.timestamp
                    processed_frame = data.get('processed_frame')
                    points = data.get('points', ())
                    contour = data.get('contour')
                    self.store_tracking_data(timestamp, points)
                    self.frame_processed.emit(timestamp, processed_frame, points, contour)
                    got_result = True
            if not got_result:
                QThread.msleep(1)
        
        # Shutdown workers
        self.capture_worker.stop()
        for worker in self.process_workers:
            worker.stop()
        self.record_worker.stop()
        
        if self._capture_thread.is_alive():
            self._capture_thread.join(timeout=2.0)
        for t in self._process_threads:
            if t.is_alive():
                t.join(timeout=2.0)
        if self._record_thread.is_alive():
            self._record_thread.join(timeout=2.0)
        
        if self.cap:
            self.cap.release()
        print("Video thread stopped and resources released.")
    
    def append_to_file(self, h5file):
        """
        Save tracking data (timestamps and centroid positions) to an HDF5 file.
        
        Creates a '/video_tracking' group in the HDF5 file and saves:
        - 'timestamps': array of frame timestamps (float)
        - 'centroid_x': array of x-coordinates of tracked centroids (int)
        - 'centroid_y': array of y-coordinates of tracked centroids (int)
        
        Tracking data is collected whenever tracking is enabled (tracking=True),
        independently of whether video recording is active. This allows you to
        save tracking data without necessarily saving the raw video file.
        
        Args:
            h5file: Open HDF5 file handle (from h5py)
            
        Returns:
            HDF5 group object containing the tracking datasets
            
        Raises:
            UserWarning: If no tracking data has been collected
            RuntimeError: If there's an error creating the HDF5 group or datasets
        """
        if len(self.timestamps) == 0:
            raise UserWarning('No tracking data found. Make sure tracking was enabled (tracking=True).')
        
        try:
            tracking_group = h5file.create_group('/videoTracking')
            
            # Save timestamps
            tracking_group.create_dataset('timestamps', data=np.array(self.timestamps))
            
            # Save centroid coordinates
            # self.points is a list of lists, where each element is a list of (x,y) tuples for one point
            # For the typical case of tracking one object, we have self.points[0] = [(x1,y1), (x2,y2), ...]
            if len(self.points) > 0 and len(self.points[0]) > 0:
                # Extract x and y coordinates from the first tracked point
                centroid_x = np.array([point[0] for point in self.points[0]])
                centroid_y = np.array([point[1] for point in self.points[0]])
                
                tracking_group.create_dataset('centroid_x', data=centroid_x)
                tracking_group.create_dataset('centroid_y', data=centroid_y)
            else:
                # No points tracked, create empty datasets
                tracking_group.create_dataset('centroid_x', data=np.array([]))
                tracking_group.create_dataset('centroid_y', data=np.array([]))
            
            return tracking_group
            
        except Exception as e:
            raise RuntimeError(f'Error saving video tracking data to file: {str(e)}')
        
    def stop(self):
        """Stops the video capture thread gracefully."""
        self._run_flag = False
        self.wait()


class VideoInterface(QObject):
    """
    Interface between video events and state machine.
    
    This class manages the connection between video-based events (e.g., ROI entry/exit,
    zone crossings) and state machine events, providing:
    
    - Event mapping: translates video detections to state machine events
    - Zone monitoring: tracks when tracked objects enter/exit defined zones
    - Named access: uses human-readable names for zones
    - Flexible configuration: supports multiple zones with different shapes
    
    The interface creates a consistent event structure:
    - Input events: '{zone_name}in' (object entered zone)
                   '{zone_name}out' (object exited zone)
    
    Zone types supported:
    - Circular zones: defined by (center_x, center_y, radius)
    - Rectangular zones: defined by (x1, y1, x2, y2) or center + dimensions
    
    Usage:
        interface = VideoInterface(
            video_thread=video_thread,
            zones={'init_zone': ('circular', (320, 240, 40))}
        )
        interface.connect_state_machine(state_machine)
        video_thread.frame_processed.connect(interface.on_frame_processed)
    
    The interface monitors the video thread's frame_processed signal and generates
    state machine events when tracked objects cross zone boundaries.
    """
    
    def __init__(self,
                 video_thread: VideoThread,
                 zones: Optional[Dict[str, Tuple[str, tuple]]] = None,
                 event_offset: int = 0,
                 debug: bool = False,
                 parent: Optional[QObject] = None):
        """
        Initialize the video interface.
        
        Args:
            video_thread: VideoThread instance to monitor for video events
            zones: Dictionary mapping zone names to zone specifications.
                  Each zone is specified as: (zone_type, coordinates)
                  - For circular zones: ('circular', (center_x, center_y, radius))
                  - For rectangular zones: ('rectangular', (x1, y1, x2, y2))
                  Example: {'init_zone': ('circular', (320, 240, 40)),
                           'left_port': ('rectangular', (100, 100, 200, 300))}
            event_offset: Starting index for event numbering (default 0).
                         Use this when combining with other input sources to avoid
                         event index collisions.
            debug: Enable debug output
            parent: Parent QObject
        """
        super().__init__(parent)
        
        self.video_thread = video_thread
        self.debug = debug
        
        # Initialize zones and tracking state
        self.zones = {}
        self.previous_zone_states = {}  # Initialize before adding zones
        
        # State machine reference
        self.state_machine = None
        self.event_mapping: Dict[str, int] = {}
        
        # Add zones if provided
        if zones is not None:
            for zone_name, (zone_type, coords) in zones.items():
                self.add_zone(zone_name, zone_type, coords)
        
        # Create event mapping: each zone gets 'in' and 'out' events
        self.events = {}
        event_index = event_offset  # Start from the provided offset
        for zone_name in self.zones.keys():
            self.events[f'{zone_name}in'] = event_index
            event_index += 1
            self.events[f'{zone_name}out'] = event_index
            event_index += 1
        
        # Connect to video thread's frame_processed signal
        if self.video_thread is not None:
            self.video_thread.frame_processed.connect(self.on_frame_processed)
            
        if self.debug:
            print(f"VideoInterface initialized with {len(self.zones)} zones")
            print(f"Events: {self.events}")
    
    def add_zone(self, zone_name: str, zone_type: str, coords: tuple):
        """
        Add a zone for monitoring.
        
        Args:
            zone_name: Name of the zone (e.g., 'init_zone', 'left_port')
            zone_type: Type of zone ('circular' or 'rectangular')
            coords: Coordinates defining the zone
                   - For circular: (center_x, center_y, radius)
                   - For rectangular: (x1, y1, x2, y2)
        
        Raises:
            ValueError: If zone_type is invalid or coordinates are malformed
        """
        if zone_type not in ['circular', 'rectangular']:
            raise ValueError(f"Invalid zone type '{zone_type}'. Must be 'circular' or 'rectangular'")
        
        if zone_type == 'circular':
            if len(coords) != 3:
                raise ValueError(f"Circular zone requires 3 coordinates (center_x, center_y, radius), got {len(coords)}")
        elif zone_type == 'rectangular':
            if len(coords) != 4:
                raise ValueError(f"Rectangular zone requires 4 coordinates (x1, y1, x2, y2), got {len(coords)}")
        
        self.zones[zone_name] = {
            'type': zone_type,
            'coords': coords
        }
        
        # Initialize previous state
        if zone_name not in self.previous_zone_states:
            self.previous_zone_states[zone_name] = False
        
        if self.debug:
            print(f"Added {zone_type} zone '{zone_name}' with coords {coords}")
    
    def remove_zone(self, zone_name: str):
        """
        Remove a zone from monitoring.
        
        Args:
            zone_name: Name of the zone to remove
        """
        if zone_name in self.zones:
            del self.zones[zone_name]
            del self.previous_zone_states[zone_name]
            if self.debug:
                print(f"Removed zone '{zone_name}'")
    
    def get_events(self) -> Dict[str, int]:
        """
        Get the event mapping created by this interface.
        
        Returns:
            Dictionary mapping event names to sequential indices.
            Each zone creates two events: '{zone}in' and '{zone}out'.
        """
        return self.events.copy()
    
    def connect_state_machine(self, state_machine):
        """
        Connect the interface to a state machine.
        
        This establishes bidirectional communication where video zone crossings
        trigger state machine events.
        
        Args:
            state_machine: StateMachine instance to connect to
        """
        self.state_machine = state_machine
        self.event_mapping = self.get_events()
        
        if self.debug:
            print(f"Connected to state machine with {len(self.event_mapping)} events")
    
    def disconnect_state_machine(self):
        """Disconnect from the current state machine."""
        self.state_machine = None
        self.event_mapping.clear()
        
        if self.debug:
            print("Disconnected from state machine")
    
    def point_in_zone(self, point: Tuple[int, int], zone_name: str) -> bool:
        """
        Check if a point is inside a zone.
        
        Args:
            point: (x, y) coordinates of the point
            zone_name: Name of the zone to check
        
        Returns:
            True if point is inside the zone, False otherwise
        """
        if zone_name not in self.zones:
            return False
        
        zone = self.zones[zone_name]
        x, y = point
        
        # Handle invalid points (from tracking failures)
        if x < 0 or y < 0:
            return False
        
        if zone['type'] == 'circular':
            center_x, center_y, radius = zone['coords']
            distance = np.sqrt((x - center_x)**2 + (y - center_y)**2)
            return distance <= radius
        
        elif zone['type'] == 'rectangular':
            x1, y1, x2, y2 = zone['coords']
            return x1 <= x <= x2 and y1 <= y <= y2
        
        return False
    
    def on_frame_processed(self, timestamp: float, frame: np.ndarray, points: Tuple):
        """
        Handle frame processed signal from video thread.
        
        This is the main callback that checks for zone crossings and generates
        state machine events. Called automatically when connected to video thread.
        
        Args:
            timestamp: Frame timestamp
            frame: Processed video frame (not used, but kept for signal compatibility)
            points: Tuple of tracked points, typically (centroid,)
        
        Note that the signal may have additional parameters not used here.
        """
        if not self.state_machine or not self.state_machine.is_active:
            return
        
        # Only process if we have valid tracking data
        if not points or len(points) == 0:
            return
        
        # Get the first tracked point (typically the centroid)
        tracked_point = points[0]
        
        # Check each zone for entry/exit
        for zone_name in self.zones.keys():
            is_in_zone = self.point_in_zone(tracked_point, zone_name)
            was_in_zone = self.previous_zone_states[zone_name]
            
            # Detect rising edge (entered zone)
            if is_in_zone and not was_in_zone:
                event_name = f'{zone_name}in'
                if event_name in self.event_mapping:
                    event_index = self.event_mapping[event_name]
                    if self.debug:
                        print(f"Zone entry detected: {zone_name} at {tracked_point}, triggering event {event_index}")
                    self.state_machine.process_input(event_index)
            
            # Detect falling edge (exited zone)
            elif not is_in_zone and was_in_zone:
                event_name = f'{zone_name}out'
                if event_name in self.event_mapping:
                    event_index = self.event_mapping[event_name]
                    if self.debug:
                        print(f"Zone exit detected: {zone_name} at {tracked_point}, triggering event {event_index}")
                    self.state_machine.process_input(event_index)
            
            # Update previous state
            self.previous_zone_states[zone_name] = is_in_zone
    
    def get_zone_info(self, zone_name: str) -> Optional[Dict]:
        """
        Get information about a specific zone.
        
        Args:
            zone_name: Name of the zone
        
        Returns:
            Dictionary with zone information or None if zone doesn't exist
        """
        return self.zones.get(zone_name)
    
    def get_all_zones(self) -> Dict[str, Dict]:
        """
        Get information about all zones.
        
        Returns:
            Dictionary mapping zone names to zone information
        """
        return self.zones.copy()
    
    def is_point_in_any_zone(self, point: Tuple[int, int]) -> List[str]:
        """
        Check which zones contain a given point.
        
        Args:
            point: (x, y) coordinates to check
        
        Returns:
            List of zone names that contain the point
        """
        zones_containing_point = []
        for zone_name in self.zones.keys():
            if self.point_in_zone(point, zone_name):
                zones_containing_point.append(zone_name)
        return zones_containing_point


# -- For testing purposes --
class VideoThreadBlackDetect(VideoThread):
    """
    A specialized video thread that detects black screens and triggers a signal.
    Inherits from VideoThread to reuse camera handling and video processing.
    """
    black_screen_detected_signal = pyqtSignal()
    
    def __init__(self, camera_index=0, save_to=None, threshold=DEFAULT_BLACK_THRESHOLD):
        super().__init__(camera_index, save_to)
        self.black_threshold = threshold

    def process_frame(self, frame):
        # Check if the screen is mostly black
        avg_intensity = np.mean(frame)
        if avg_intensity < self.black_threshold:
            self.black_screen_detected_signal.emit()
        return (frame, (), None)  # Return the frame, empty points tuple, and no contour


def count_video_frames(video_path):
    """
    Manually count frames by reading through the entire video.
    This is slower but works with any video format.
    """
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return 0
    
    frame_count = 0
    while True:
        ret, _ = cap.read()
        if not ret:
            break
        frame_count += 1
    
    cap.release()
    return frame_count
```

- `VideoThread.__init__` creates a `ContourTracker` strategy, `ResultBus`, and injects them into a generic `ProcessWorker`
- All forwarding methods (`set_threshold`, `set_mask`, etc.) delegate to `self.contour_tracker` instead of `self.process_workers[0]`
- Result draining unpacks `WorkerResult.data` dicts into the existing signal signature
- `add_process_worker` updated to handle bus-mode workers (no `raw_buffer` → no capture fan-out)

#### [locomotion_processor.py](file:///home/jaralab/src/ptparadigms/locomotion_processor.py)

```diff:locomotion_processor.py
"""
Real-time locomotion processor for locomotor action space paradigm.

This module is designed to be highly modular, thread-safe, and Cython-ready.
It does not import any GUI or PyQt modules, making it suitable for running in
a background worker thread or compiling to a C extension down the line.
"""

import numpy as np
from typing import Tuple, Dict, Any, Optional
import time
import threading

try:
    from phonotaxis.videoworkers import ProcessWorker
    from phonotaxis.sharedbuffer import SharedFrameBuffer, ResultBuffer
except ImportError:
    # Fallback to base object if phonotaxis is not on the path
    ProcessWorker = object
    SharedFrameBuffer = object
    ResultBuffer = object


# Cython-compatible structure placeholder
class LocomotionState:
    """
    Lightweight, flat state container representing instantaneous kinematics.
    Uses primitive types for easy translation to C-structs/Cython definitions.
    """
    __slots__ = (
        'timestamp', 'x', 'y', 'velocity', 'heading', 
        'angular_velocity', 'contingency_met', 'points', 'orientation'
    )
    
    def __init__(self):
        self.timestamp: float = 0.0
        self.x: float = -1.0
        self.y: float = -1.0
        self.velocity: float = 0.0
        self.heading: float = 0.0
        self.angular_velocity: float = 0.0
        self.contingency_met: bool = False
        self.points: int = 0
        self.orientation: float = 0.0


    def to_dict(self) -> Dict[str, Any]:
        """Convert state to dictionary for convenient logging/Qt signals."""
        return {
            'timestamp': self.timestamp,
            'x': self.x,
            'y': self.y,
            'velocity': self.velocity,
            'heading': self.heading,
            'angular_velocity': self.angular_velocity,
            'contingency_met': self.contingency_met,
            'points': self.points,
            'orientation':self.orientation
        }


class LocomotionProcessor:
    """
    High-performance computational engine for real-time kinematics extraction.
    Uses pre-allocated NumPy ring buffers for memory alignment, suitable for
    GIL-free Cython memoryviews and multi-threaded calculations.
    """
    def __init__(self, buffer_size: int = 600):
        self.buffer_size = buffer_size
        self.ptr = 0  # Write pointer
        self.count = 0  # Total processed frames
        
        # Pre-allocated circular buffers (Cython memoryview compatible)
        self.buf_timestamps = np.zeros(buffer_size, dtype=np.float64)
        self.buf_x = np.zeros(buffer_size, dtype=np.float64)
        self.buf_y = np.zeros(buffer_size, dtype=np.float64)
        self.buf_velocity = np.zeros(buffer_size, dtype=np.float64)
        self.buf_heading = np.zeros(buffer_size, dtype=np.float64)
        self.buf_angular_velocity = np.zeros(buffer_size, dtype=np.float64)
        self.buf_points = np.zeros(buffer_size, dtype=np.int64)
        self.buf_contingency_met = np.zeros(buffer_size, dtype=np.bool_)
        
        # Contingency thresholds (modifiable at runtime)
        self.velocity_threshold = 100.0  # px/s
        self.angular_velocity_min = 2.0  # rad/s
        self.angular_velocity_max = 3.0  # rad/s
        self.point_threshold = 50
        self.growth_rate = 300
        self.shrink_rate = 100
        
        # Current accumulated points
        self.current_points = 0
        
        # Keep track of previous state for delta calculations
        self.prev_time = 0.0
        self.prev_x = -1.0
        self.prev_y = -1.0
        self.prev_heading = 0.0
        self.prev_orientation = 0.0
        
    def reset(self):
        """Reset the processor state, points, and circular buffers."""
        self.ptr = 0
        self.count = 0
        self.current_points = 0
        self.prev_time = 0.0
        self.prev_x = -1.0
        self.prev_y = -1.0
        self.prev_heading = 0.0
        self.prev_orientation = 0.0
        
        self.buf_timestamps.fill(0)
        self.buf_x.fill(-1)
        self.buf_y.fill(-1)
        self.buf_velocity.fill(0)
        self.buf_heading.fill(0)
        self.buf_angular_velocity.fill(0)
        self.buf_points.fill(0)
        self.buf_contingency_met.fill(False)
        
    def update_contingency_params(self, 
                                  velocity_threshold: float,
                                  angular_velocity_min: float,
                                  angular_velocity_max: float,
                                  point_threshold: int,
                                  growth_rate = int,
                                  shrink_rate = int):
        """Update kinematic thresholds thread-safely."""
        self.velocity_threshold = velocity_threshold
        self.angular_velocity_min = angular_velocity_min
        self.angular_velocity_max = angular_velocity_max
        self.point_threshold = point_threshold
        self.growth_rate = growth_rate
        self.shrink_rate = shrink_rate

    def process_frame(self, timestamp: float, centroid: Tuple[int, int], orientation: float = 0.0) -> LocomotionState:
        """
        Process a single incoming video frame's coordinates.
        This function performs raw kinematics extraction, aligns temporal signals,
        checks if the animal meets target parameters, and updates running counts.
        
        Note: Designed to be fully compiled without Python runtime helpers in Cython.
        """
        state = LocomotionState()
        state.timestamp = timestamp
        state.x = float(centroid[0])
        state.y = float(centroid[1])
        state.orientation = orientation

        
        # Avoid division by zero and invalid tracking coordinates (-1, -1)
        if state.x >= 0 and state.y >= 0 and self.prev_x >= 0 and self.prev_y >= 0:
            dt = timestamp - self.prev_time
            if dt > 0.001:  # Prevent division by tiny time slices
                # Compute velocity: pixel distance / dt
                dx = state.x - self.prev_x
                dy = state.y - self.prev_y
                distance = np.sqrt(dx * dx + dy * dy)
                state.velocity = distance / dt
                
                # Compute heading (direction of movement velocity vector)
                if distance > 0.1:  # Only compute heading if moving
                    state.heading = np.arctan2(dy, dx)
                    
                    # Compute angular velocity: change in orientation / dt
                    d_heading = state.heading - self.prev_heading
                    d_orientation = state.orientation - self.prev_orientation
                    # Wrap difference to [-pi/2, pi/2] to handle ellipse orientation wrap-around
                    d_orientation = (d_orientation + np.pi/2) % np.pi - np.pi/2
                    # Wrap difference to [-pi, pi] to handle wrap-around
                    d_heading = (d_heading + np.pi) % (2 * np.pi) - np.pi
                    state.angular_velocity = abs(d_orientation) / dt

                    
                    # Update previous heading
                    self.prev_heading = state.heading
                    self.prev_orientation = state.orientation
                else:
                    state.heading = self.prev_heading
                    state.angular_velocity = 0.0
        else:
            state.velocity = 0.0
            state.heading = self.prev_heading
            state.angular_velocity = 0.0
            dt = timestamp
            
        # Check contingencies
        v_ok = state.velocity >= self.velocity_threshold
        w_ok = self.angular_velocity_min <= state.angular_velocity <= self.angular_velocity_max
        state.contingency_met = v_ok and w_ok
        
        # Update point accumulation logic (e.g. 1 point for every frame contingency is met)
        if state.contingency_met:
            self.current_points += self.growth_rate*dt
        else:
            self.current_points = max(0,self.current_points - self.shrink_rate*dt)
            
        state.points = self.current_points
        
        # Save previous frame tracking values
        if state.x >= 0 and state.y >= 0:
            self.prev_x = state.x
            self.prev_y = state.y
            self.prev_time = timestamp
            
        # Write to circular buffers
        self.buf_timestamps[self.ptr] = state.timestamp
        self.buf_x[self.ptr] = state.x
        self.buf_y[self.ptr] = state.y
        self.buf_velocity[self.ptr] = state.velocity
        self.buf_heading[self.ptr] = state.heading
        self.buf_angular_velocity[self.ptr] = state.angular_velocity
        self.buf_points[self.ptr] = state.points
        self.buf_contingency_met[self.ptr] = state.contingency_met
        
        # Advance ring buffer write pointer
        self.ptr = (self.ptr + 1) % self.buffer_size
        self.count += 1
        
        return state

    def get_history(self, num_points: int = 100) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """
        Retrieve aligned history slice in chronological order.
        Returns: (timestamps, velocities, angular_velocities, points)
        """
        n = min(num_points, self.count, self.buffer_size)
        if n == 0:
            empty = np.array([], dtype=np.float64)
            return empty, empty, empty, np.array([], dtype=np.int64)
            
        # Reconstruction slice indices
        indices = np.zeros(n, dtype=np.int32)
        start_idx = (self.ptr - n) % self.buffer_size
        for i in range(n):
            indices[i] = (start_idx + i) % self.buffer_size
            
        return (
            self.buf_timestamps[indices],
            self.buf_velocity[indices],
            self.buf_angular_velocity[indices],
            self.buf_points[indices]
        )

    def append_to_file(self, h5file):
        """Save history of locomotion data to HDF5."""
        if self.count == 0:
            return
        
        # Get all processed history
        n = min(self.count, self.buffer_size)
        indices = np.zeros(n, dtype=np.int32)
        start_idx = (self.ptr - n) % self.buffer_size
        for i in range(n):
            indices[i] = (start_idx + i) % self.buffer_size
            
        group = h5file.create_group('locomotion')
        group.create_dataset('timestamps', data=self.buf_timestamps[indices])
        group.create_dataset('x', data=self.buf_x[indices])
        group.create_dataset('y', data=self.buf_y[indices])
        group.create_dataset('velocity', data=self.buf_velocity[indices])
        group.create_dataset('heading', data=self.buf_heading[indices])
        group.create_dataset('angular_velocity', data=self.buf_angular_velocity[indices])
        group.create_dataset('points', data=self.buf_points[indices])
        group.create_dataset('contingency_met', data=self.buf_contingency_met[indices])


class LocomotionProcessWorker:
    """
    Background worker that runs alongside the primary ProcessWorker.
    Instead of recalculating contour tracking, it polls the primary worker's
    results buffer, fetches the latest centroid/orientation/timestamp,
    and updates the LocomotionProcessor.
    """
    def __init__(self, primary_worker: ProcessWorker, processor: LocomotionProcessor):
        self.primary_worker = primary_worker
        self.processor = processor
        self.result_buffer = ResultBuffer()  # Dummy result buffer to satisfy VideoThread
        self.running = True
        
        self.state_lock = threading.Lock()
        self.latest_state: Optional[LocomotionState] = None
        
        # Intercept primary worker's process_frame to capture orientations thread-safely
        self.orientations_lock = threading.Lock()
        self.latest_orientations = (0.0,)
        
        self._wrap_primary_process_frame()

    def _wrap_primary_process_frame(self):
        if self.primary_worker is not None and hasattr(self.primary_worker, 'process_frame'):
            original_process_frame = self.primary_worker.process_frame
            
            def wrapped_process_frame(frame):
                res = original_process_frame(frame)
                # res is (processed_frame, points, largest_contour, orientations)
                if res is not None and len(res) == 4:
                    with self.orientations_lock:
                        self.latest_orientations = res[3]
                return res
                
            self.primary_worker.process_frame = wrapped_process_frame

    def run(self):
        last_timestamp = -1.0
        while self.running:
            # Poll the primary worker's result buffer without clearing/consuming it
            # We access the internal locked result of the primary worker's result buffer
            res = None
            if self.primary_worker is not None and hasattr(self.primary_worker, 'result_buffer') and self.primary_worker.result_buffer is not None:
                with self.primary_worker.result_buffer._lock:
                    res = self.primary_worker.result_buffer._result
                
            if res is not None:
                timestamp, processed_frame, points, contour = res
                if timestamp > last_timestamp:
                    last_timestamp = timestamp
                    
                    # Extract centroid
                    centroid = points[0] if points and len(points) > 0 else (-1, -1)
                    
                    # Fetch orientations captured from process_frame intercept
                    with self.orientations_lock:
                        orientation = self.latest_orientations[0]
                        
                    # Calculate new locomotion state
                    state = self.processor.process_frame(timestamp, centroid, orientation)
                    
                    with self.state_lock:
                        self.latest_state = state
            
            # Prevent tight loop/high CPU usage
            time.sleep(0.001)

    def stop(self):
        self.running = False

    def get_latest_state(self) -> Optional[LocomotionState]:
        """Retrieve the last calculated locomotion state thread-safely."""
        with self.state_lock:
            return self.latest_state
===
"""
Real-time locomotion processor for locomotor action space paradigm.

This module is designed to be highly modular, thread-safe, and Cython-ready.
It does not import any GUI or PyQt modules, making it suitable for running in
a background worker thread or compiling to a C extension down the line.
"""

import numpy as np
from typing import Tuple, Dict, Any, Optional
import time
import threading

try:
    from phonotaxis.videoworkers import ProcessWorker
    from phonotaxis.sharedbuffer import SharedFrameBuffer, ResultBuffer
    from phonotaxis.resultbus import WorkerResult
except ImportError:
    # Fallback to base object if phonotaxis is not on the path
    ProcessWorker = object
    SharedFrameBuffer = object
    ResultBuffer = object
    WorkerResult = object


# Cython-compatible structure placeholder
class LocomotionState:
    """
    Lightweight, flat state container representing instantaneous kinematics.
    Uses primitive types for easy translation to C-structs/Cython definitions.
    """
    __slots__ = (
        'timestamp', 'x', 'y', 'velocity', 'heading', 
        'angular_velocity', 'contingency_met', 'points', 'orientation'
    )
    
    def __init__(self):
        self.timestamp: float = 0.0
        self.x: float = -1.0
        self.y: float = -1.0
        self.velocity: float = 0.0
        self.heading: float = 0.0
        self.angular_velocity: float = 0.0
        self.contingency_met: bool = False
        self.points: int = 0
        self.orientation: float = 0.0


    def to_dict(self) -> Dict[str, Any]:
        """Convert state to dictionary for convenient logging/Qt signals."""
        return {
            'timestamp': self.timestamp,
            'x': self.x,
            'y': self.y,
            'velocity': self.velocity,
            'heading': self.heading,
            'angular_velocity': self.angular_velocity,
            'contingency_met': self.contingency_met,
            'points': self.points,
            'orientation':self.orientation
        }


class LocomotionProcessor:
    """
    High-performance computational engine for real-time kinematics extraction.
    Uses pre-allocated NumPy ring buffers for memory alignment, suitable for
    GIL-free Cython memoryviews and multi-threaded calculations.
    """
    def __init__(self, buffer_size: int = 600):
        self.buffer_size = buffer_size
        self.ptr = 0  # Write pointer
        self.count = 0  # Total processed frames
        
        # Pre-allocated circular buffers (Cython memoryview compatible)
        self.buf_timestamps = np.zeros(buffer_size, dtype=np.float64)
        self.buf_x = np.zeros(buffer_size, dtype=np.float64)
        self.buf_y = np.zeros(buffer_size, dtype=np.float64)
        self.buf_velocity = np.zeros(buffer_size, dtype=np.float64)
        self.buf_heading = np.zeros(buffer_size, dtype=np.float64)
        self.buf_angular_velocity = np.zeros(buffer_size, dtype=np.float64)
        self.buf_points = np.zeros(buffer_size, dtype=np.int64)
        self.buf_contingency_met = np.zeros(buffer_size, dtype=np.bool_)
        
        # Contingency thresholds (modifiable at runtime)
        self.velocity_threshold = 100.0  # px/s
        self.angular_velocity_min = 2.0  # rad/s
        self.angular_velocity_max = 3.0  # rad/s
        self.point_threshold = 50
        self.growth_rate = 300
        self.shrink_rate = 100
        
        # Current accumulated points
        self.current_points = 0
        
        # Keep track of previous state for delta calculations
        self.prev_time = 0.0
        self.prev_x = -1.0
        self.prev_y = -1.0
        self.prev_heading = 0.0
        self.prev_orientation = 0.0
        
    def reset(self):
        """Reset the processor state, points, and circular buffers."""
        self.ptr = 0
        self.count = 0
        self.current_points = 0
        self.prev_time = 0.0
        self.prev_x = -1.0
        self.prev_y = -1.0
        self.prev_heading = 0.0
        self.prev_orientation = 0.0
        
        self.buf_timestamps.fill(0)
        self.buf_x.fill(-1)
        self.buf_y.fill(-1)
        self.buf_velocity.fill(0)
        self.buf_heading.fill(0)
        self.buf_angular_velocity.fill(0)
        self.buf_points.fill(0)
        self.buf_contingency_met.fill(False)
        
    def update_contingency_params(self, 
                                  velocity_threshold: float,
                                  angular_velocity_min: float,
                                  angular_velocity_max: float,
                                  point_threshold: int,
                                  growth_rate = int,
                                  shrink_rate = int):
        """Update kinematic thresholds thread-safely."""
        self.velocity_threshold = velocity_threshold
        self.angular_velocity_min = angular_velocity_min
        self.angular_velocity_max = angular_velocity_max
        self.point_threshold = point_threshold
        self.growth_rate = growth_rate
        self.shrink_rate = shrink_rate

    def process_frame(self, timestamp: float, centroid: Tuple[int, int], orientation: float = 0.0) -> LocomotionState:
        """
        Process a single incoming video frame's coordinates.
        This function performs raw kinematics extraction, aligns temporal signals,
        checks if the animal meets target parameters, and updates running counts.
        
        Note: Designed to be fully compiled without Python runtime helpers in Cython.
        """
        state = LocomotionState()
        state.timestamp = timestamp
        state.x = float(centroid[0])
        state.y = float(centroid[1])
        state.orientation = orientation

        
        # Avoid division by zero and invalid tracking coordinates (-1, -1)
        if state.x >= 0 and state.y >= 0 and self.prev_x >= 0 and self.prev_y >= 0:
            dt = timestamp - self.prev_time
            if dt > 0.001:  # Prevent division by tiny time slices
                # Compute velocity: pixel distance / dt
                dx = state.x - self.prev_x
                dy = state.y - self.prev_y
                distance = np.sqrt(dx * dx + dy * dy)
                state.velocity = distance / dt
                
                # Compute heading (direction of movement velocity vector)
                if distance > 0.1:  # Only compute heading if moving
                    state.heading = np.arctan2(dy, dx)
                    
                    # Compute angular velocity: change in orientation / dt
                    d_heading = state.heading - self.prev_heading
                    d_orientation = state.orientation - self.prev_orientation
                    # Wrap difference to [-pi/2, pi/2] to handle ellipse orientation wrap-around
                    d_orientation = (d_orientation + np.pi/2) % np.pi - np.pi/2
                    # Wrap difference to [-pi, pi] to handle wrap-around
                    d_heading = (d_heading + np.pi) % (2 * np.pi) - np.pi
                    state.angular_velocity = abs(d_orientation) / dt

                    
                    # Update previous heading
                    self.prev_heading = state.heading
                    self.prev_orientation = state.orientation
                else:
                    state.heading = self.prev_heading
                    state.angular_velocity = 0.0
        else:
            state.velocity = 0.0
            state.heading = self.prev_heading
            state.angular_velocity = 0.0
            dt = timestamp
            
        # Check contingencies
        v_ok = state.velocity >= self.velocity_threshold
        w_ok = self.angular_velocity_min <= state.angular_velocity <= self.angular_velocity_max
        state.contingency_met = v_ok and w_ok
        
        # Update point accumulation logic (e.g. 1 point for every frame contingency is met)
        if state.contingency_met:
            self.current_points += self.growth_rate*dt
        else:
            self.current_points = max(0,self.current_points - self.shrink_rate*dt)
            
        state.points = self.current_points
        
        # Save previous frame tracking values
        if state.x >= 0 and state.y >= 0:
            self.prev_x = state.x
            self.prev_y = state.y
            self.prev_time = timestamp
            
        # Write to circular buffers
        self.buf_timestamps[self.ptr] = state.timestamp
        self.buf_x[self.ptr] = state.x
        self.buf_y[self.ptr] = state.y
        self.buf_velocity[self.ptr] = state.velocity
        self.buf_heading[self.ptr] = state.heading
        self.buf_angular_velocity[self.ptr] = state.angular_velocity
        self.buf_points[self.ptr] = state.points
        self.buf_contingency_met[self.ptr] = state.contingency_met
        
        # Advance ring buffer write pointer
        self.ptr = (self.ptr + 1) % self.buffer_size
        self.count += 1
        
        return state

    def get_history(self, num_points: int = 100) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """
        Retrieve aligned history slice in chronological order.
        Returns: (timestamps, velocities, angular_velocities, points)
        """
        n = min(num_points, self.count, self.buffer_size)
        if n == 0:
            empty = np.array([], dtype=np.float64)
            return empty, empty, empty, np.array([], dtype=np.int64)
            
        # Reconstruction slice indices
        indices = np.zeros(n, dtype=np.int32)
        start_idx = (self.ptr - n) % self.buffer_size
        for i in range(n):
            indices[i] = (start_idx + i) % self.buffer_size
            
        return (
            self.buf_timestamps[indices],
            self.buf_velocity[indices],
            self.buf_angular_velocity[indices],
            self.buf_points[indices]
        )

    def append_to_file(self, h5file):
        """Save history of locomotion data to HDF5."""
        if self.count == 0:
            return
        
        # Get all processed history
        n = min(self.count, self.buffer_size)
        indices = np.zeros(n, dtype=np.int32)
        start_idx = (self.ptr - n) % self.buffer_size
        for i in range(n):
            indices[i] = (start_idx + i) % self.buffer_size
            
        group = h5file.create_group('locomotion')
        group.create_dataset('timestamps', data=self.buf_timestamps[indices])
        group.create_dataset('x', data=self.buf_x[indices])
        group.create_dataset('y', data=self.buf_y[indices])
        group.create_dataset('velocity', data=self.buf_velocity[indices])
        group.create_dataset('heading', data=self.buf_heading[indices])
        group.create_dataset('angular_velocity', data=self.buf_angular_velocity[indices])
        group.create_dataset('points', data=self.buf_points[indices])
        group.create_dataset('contingency_met', data=self.buf_contingency_met[indices])


class LocomotionStrategy:
    """
    Strategy callable for kinematic processing via the generic
    ``ProcessWorker``.

    Subscribes to contour-tracker results via the ``ResultBus``
    (bus mode), eliminating the need for monkey-patching or direct
    internal buffer access.

    Call signature (bus mode): ``(WorkerResult) -> dict``
    """

    def __init__(self, processor: LocomotionProcessor):
        self.processor = processor
        self.state_lock = threading.Lock()
        self.latest_state: Optional[LocomotionState] = None

    def __call__(self, msg) -> dict:
        """
        Process a contour-tracker result message.

        Args:
            msg: ``WorkerResult`` from the contour-tracker worker.

        Returns:
            dict with the computed ``LocomotionState`` fields.
        """
        data = msg.data
        points = data.get('points', ())
        orientations = data.get('orientations', (0.0,))

        centroid = points[0] if points and len(points) > 0 else (-1, -1)
        orientation = orientations[0] if orientations else 0.0

        state = self.processor.process_frame(msg.timestamp, centroid, orientation)

        with self.state_lock:
            self.latest_state = state

        return state.to_dict()

    def get_latest_state(self) -> Optional[LocomotionState]:
        """Retrieve the last calculated locomotion state thread-safely."""
        with self.state_lock:
            return self.latest_state
```

- **`LocomotionProcessWorker` replaced with `LocomotionStrategy`** — a clean callable that receives `WorkerResult` messages via the `ResultBus`
- Eliminates: monkey-patching `process_frame`, direct `_lock`/`_result` access, standalone `run()` loop

#### [locomotion_action_space.py](file:///home/jaralab/src/ptparadigms/locomotion_action_space.py)

```diff:locomotion_action_space.py
"""
Locomotor Action Space Learning Paradigm.

This paradigm requires mice to explore their locomotion "action space" (velocity
and angular velocity contingencies) to earn points and trigger water rewards,
guided by auditory feedback.

The computational work is performed asynchronously in a background thread to prevent
GUI freeze, and the results are visualized in real time.
"""

import sys
import numpy as np
from bidict import bidict
from PyQt6.QtWidgets import QWidget, QMainWindow, QHBoxLayout, QVBoxLayout, QLabel
from PyQt6.QtCore import QThread, pyqtSignal, pyqtSlot, QPointF, Qt
from PyQt6.QtGui import QPainter, QColor, QPen, QPolygonF

# Import phonotaxis framework
from phonotaxis import gui
from phonotaxis import widgets
# from phonotaxis import soundmodule
from phonotaxis import controller
from phonotaxis import arduinomodule
from phonotaxis import videomodule
from phonotaxis import statematrix
from phonotaxis import utils
from phonotaxis import emulator
from phonotaxis import savedata
from phonotaxis import config

# Import locomotor processor
import threading
from locomotion_processor import LocomotionProcessor, LocomotionProcessWorker


try:
    import cv2
except ImportError:
    cv2 = None

PARADIGM_NAME = 'locomotion_action_space'

# --- Video tracking defaults ---
DEFAULT_MASK = [320, 240, 250]
DEFAULT_IZ_RADIUS_PX = 75

# --- Sound settings ---
SAMPLING_RATE = 44100

# --- Sound IDs ---
SOUND_ID_TICK = 10     # Point increment sound
SOUND_ID_BEACON = 11   # Sound indicating reward is available
SOUND_ID_REWARD = 12   # Sound played during water delivery

# --- Inputs and Outputs ---
# Virtual input 'Goal' creates 'Goalin' and 'Goalout' (indices 0 and 1)
VIDEO_INPUTS = ['Goal']
ARDUINO_INPUTS = list(config.INPUT_PINS.keys())
INPUTS = VIDEO_INPUTS + ARDUINO_INPUTS  # Goal, L, R
OUTPUTS = list(config.OUTPUT_PINS.keys())


class LocomotionWorker(QThread):
    """
    Background worker that receives raw camera tracking coordinates,
    updates the locomotion processor, and emits thread-safe signals for the GUI.
    """
    state_updated = pyqtSignal(dict)
    point_scored = pyqtSignal(int)
    goal_reached = pyqtSignal()

    def __init__(self, processor: LocomotionProcessor, loco_process_worker: LocomotionProcessWorker = None):
        super().__init__()
        self.processor = processor
        self.loco_process_worker = loco_process_worker
        self.goal_notified = False
        self.last_points = 0.0

    def reset_goal(self):
        """Reset the goal flag to allow triggering a new goal."""
        self.goal_notified = False
        self.last_points = 0.0

    @pyqtSlot(float, object, tuple, object)
    def on_frame_processed(self, timestamp: float, frame: np.ndarray, points: tuple, contour: object):
        """
        Slot connected to VideoThread's frame_processed signal.
        Processes kinematics in a thread-safe background loop.
        """
        # Extract centroid coordinates
        centroid = points[0] if points and len(points) > 0 else (-1, -1)
        
        if self.loco_process_worker is not None:
            state = self.loco_process_worker.get_latest_state()
            if state is None:
                return
        else:
            state = self.processor.process_frame(timestamp, centroid)
            
        points_value = state.points
        prev_pts = self.last_points
        self.last_points = points_value
        
        # Emit calculated state
        self.state_updated.emit(state.to_dict())
        
        # Check if points increased
        if points_value > prev_pts:
            self.point_scored.emit(int(points_value))
            
        # Check if threshold reached
        if points_value >= self.processor.point_threshold and not self.goal_notified:
            self.goal_notified = True
            self.goal_reached.emit()



class RealTimePlotWidget(QWidget):
    """
    High-performance real-time scrolling visualization widget using QPainter.
    Avoids high CPU overhead of Matplotlib, plotting smooth rolling metrics.
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(450, 450)
        
        # Trace buffers
        self.history_size = 300
        self.timestamps = []
        self.velocities = []
        self.angular_velocities = []
        self.points = []
        self.contingency_met = []
        
        # Copy of current thresholds
        self.v_thresh = 100.0
        self.w_min = 2.0
        self.w_max = 3.0
        self.p_thresh = 50
        
        # Modern, dark-mode aesthetics
        self.bg_color = QColor(30, 30, 36)
        self.grid_color = QColor(70, 70, 80, 120)
        self.text_color = QColor(230, 230, 240)
        
        self.color_vel = QColor(52, 152, 219)         # Tango Sky Blue
        self.color_omega = QColor(46, 204, 113)       # Chameleon Green
        self.color_pts = QColor(241, 196, 15)         # Bright Amber
        self.color_thresh = QColor(231, 76, 60, 180)   # Coral Red
        self.color_contingency = QColor(155, 89, 182, 35) # Translucent Lavender

    def set_params(self, v_thresh: float, w_min: float, w_max: float, p_thresh: int):
        """Update display boundaries dynamically."""
        self.v_thresh = v_thresh
        self.w_min = w_min
        self.w_max = w_max
        self.p_thresh = p_thresh
        self.update()

    def update_data(self, state_dict: dict):
        """Append incoming state metrics to scrolling trace."""
        self.timestamps.append(state_dict['timestamp'])
        self.velocities.append(state_dict['velocity'])
        self.angular_velocities.append(state_dict['angular_velocity'])
        self.points.append(state_dict['points'])
        self.contingency_met.append(state_dict['contingency_met'])
        
        if len(self.timestamps) > self.history_size:
            self.timestamps.pop(0)
            self.velocities.pop(0)
            self.angular_velocities.pop(0)
            self.points.pop(0)
            self.contingency_met.pop(0)
            
        self.update()

    def clear_data(self):
        """Flush plot data."""
        self.timestamps.clear()
        self.velocities.clear()
        self.angular_velocities.clear()
        self.points.clear()
        self.contingency_met.clear()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        w = self.width()
        h = self.height()
        
        # Outer card background
        painter.setBrush(self.bg_color)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(0, 0, w, h, 10.0, 10.0)
        
        # Sub-panel layout slices
        padding = 18
        plot_h = (h - 4 * padding) / 3
        
        max_vel = max(self.velocities) if self.velocities else 0.0
        max_omega = max(self.angular_velocities) if self.angular_velocities else 0.0
        max_pts = max(self.points) if self.points else 0
        
        # Draw three sub-axes
        self.draw_subplot(painter, 0, padding, w, plot_h, "Velocity", self.velocities, 
                          0.0, max(150.0, max_vel), self.color_vel, "px/s", 
                          thresh_val=self.v_thresh)
        
        self.draw_subplot(painter, 1, 2 * padding + plot_h, w, plot_h, "Angular Velocity", 
                          self.angular_velocities, 0.0, max(4.0, max_omega), 
                          self.color_omega, "rad/s", band_val=(self.w_min, self.w_max))
                          
        self.draw_subplot(painter, 2, 3 * padding + 2 * plot_h, w, plot_h, "Points Earned", 
                          self.points, 0.0, max(float(self.p_thresh), float(max_pts)), 
                          self.color_pts, "pts", thresh_val=self.p_thresh, 
                          highlight_threshold=True)

    def draw_subplot(self, painter, index, top, w, h, title, data, y_min, y_max, 
                     trace_color, units, thresh_val=None, band_val=None, 
                     highlight_threshold=False):
        left_margin = 70
        right_margin = 90
        plot_w = w - left_margin - right_margin
        
        # Border box
        painter.setPen(QPen(QColor(80, 80, 95), 1.5))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(int(left_margin), int(top), int(plot_w), int(h), 4.0, 4.0)
        
        # Horizontal middle grid
        painter.setPen(QPen(self.grid_color, 1, Qt.PenStyle.DashLine))
        painter.drawLine(int(left_margin), int(top + h/2), int(left_margin + plot_w), int(top + h/2))
        
        # Panel Title
        painter.setPen(self.text_color)
        font = painter.font()
        font.setPointSize(9)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(12, int(top + 18), title)
        
        # Current Value Display
        curr_val_str = f"0.0 {units}"
        if data:
            curr_val_str = f"{data[-1]:.1f} {units}" if not isinstance(data[-1], int) else f"{data[-1]} {units}"
            
        font.setPointSize(10)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(trace_color)
        painter.drawText(int(w - right_margin + 12), int(top + h/2 + 5), curr_val_str)
        
        # Y Axis Bounds
        painter.setPen(QColor(130, 130, 140))
        font.setPointSize(7)
        font.setBold(False)
        painter.setFont(font)
        painter.drawText(12, int(top + h - 5), f"{y_min:.1f}")
        painter.drawText(12, int(top + 12), f"{y_max:.1f}")
        
        y_range = y_max - y_min
        if y_range <= 0.0:
            y_range = 1.0
            
        def to_y_pixel(val):
            frac = (val - y_min) / y_range
            frac = max(0.0, min(1.0, frac))
            return top + h - (frac * h)
            
        # Draw threshold boundary
        if thresh_val is not None:
            y_py = to_y_pixel(thresh_val)
            if highlight_threshold and data and data[-1] >= thresh_val:
                painter.setPen(QPen(QColor(46, 204, 113, 200), 2))  # Glowing green success line
            else:
                painter.setPen(QPen(self.color_thresh, 1, Qt.PenStyle.DashDotLine))
            painter.drawLine(int(left_margin), int(y_py), int(left_margin + plot_w), int(y_py))
            
        # Draw contingency target band
        if band_val is not None:
            y_low = to_y_pixel(band_val[0])
            y_high = to_y_pixel(band_val[1])
            painter.setBrush(self.color_contingency)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRect(int(left_margin), int(y_high), int(plot_w), int(y_low - y_high))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            
        # Draw trace line
        if len(data) > 1:
            poly = QPolygonF()
            n = len(data)
            for i in range(n):
                frac_x = i / (self.history_size - 1)
                px = left_margin + frac_x * plot_w
                py = to_y_pixel(data[i])
                poly.append(QPointF(px, py))
                
            painter.setPen(QPen(trace_color, 2))
            painter.drawPolyline(poly)


class Paradigm(QMainWindow):
    """
    Main Paradigm subclass managing the locomotor learning task session.
    """
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Locomotor Action Space Paradigm")
        self.setWindowIcon(gui.create_icon())
        self.name = PARADIGM_NAME

        # -- Connect status logger --
        self.messagebar = gui.Messenger()
        self.messagebar.timed_message.connect(self._show_message)
        self.messagebar.collect('Locomotor Action Space Paradigm initialized')

        # -- Core state objects --
        self.session_running = False
        self.controller = controller.SessionController(debug=False)
        
        # Tracking video display widgetf
        self.video_widget = widgets.VideoWidget(
            controls=True, 
            threshold=config.DEFAULT_BLACK_THRESHOLD if hasattr(config, 'DEFAULT_BLACK_THRESHOLD') else 128,
            minarea=config.DEFAULT_MINIMUM_AREA if hasattr(config, 'DEFAULT_MINIMUM_AREA') else 4000,
            initzone_radius=DEFAULT_IZ_RADIUS_PX,
            mask_radius=DEFAULT_MASK[2]
        )
        self._uncheck_binary_mask_mode()
        self.savedata_widget = savedata.SaveData(datadir=config.DATA_PATH)

        # Real-time data visualization
        self.plot_widget = RealTimePlotWidget()

        # Connect controller signals
        self.controller.session_started.connect(self.start_session)
        self.controller.session_stopped.connect(self.stop_session)
        self.controller.prepare_next_trial.connect(self.prepare_next_trial)
        self.controller.log_message.connect(self.messagebar.collect)
        self.savedata_widget.button.clicked.connect(self.save_to_file)
        self.savedata_widget.log_message.connect(self.messagebar.collect)

        # -- Trial metrics choices container --
        self.results = utils.EnumContainer()
        self.results.labels['reward'] = bidict({'none': 0, 'left': 1, 'right': 2})
        self.results['reward'] = []

        # -- Parameters Container --
        self.session_info = widgets.SessionInfo()
        self.session_info.set_values({
            'subject': 'subject000',
            'trainer': '',
            'maxSessionDuration': float('inf'),
            'maxTrials': float('inf')
        })

        # Locomotor parameters
        self.params = gui.Container()
        self.params['velocityThreshold'] = gui.NumericParam('Velocity threshold', value=100.0, units='px/s',
                                                            group='Locomotion params')
        self.params['angularVelocityMin'] = gui.NumericParam('Angular velocity min', value=2.0, units='rad/s',
                                                            group='Locomotion params')
        self.params['angularVelocityMax'] = gui.NumericParam('Angular velocity max', value=3.0, units='rad/s',
                                                            group='Locomotion params')
        self.params['pointThreshold'] = gui.NumericParam('Point threshold', value=50, units='pts',
                                                            group='Locomotion params')
        self.params['growthRate'] = gui.NumericParam('Growth rate', value=300, units = 'pts/s',
                                                     group='Locomotion params')
        self.params['shrinkRate'] = gui.NumericParam('Shrink rate', value=100, units='pts/s',
                                                      group='Locomotion params')
        self.loco_params = self.params.layout_group('Locomotion params')
        
        # Audio parameters
        # self.params['soundDuration'] = gui.NumericParam('Sound duration', value=0.4, units='s',
        #                                                 group='Sound params')
        # self.params['soundAmplitude'] = gui.NumericParam('Sound amplitude', value=0.5, units='0-1',
        #                                                 group='Sound params')
        # self.sound_params = self.params.layout_group('Sound params')

        # Valve parameters
        self.params['valveDuration'] = gui.NumericParam('Valve duration', value=0.1, units='s', 
                                                        group='Valve params')
        self.valve_params = self.params.layout_group('Valve params')

        # -- Setup layout --
        self.central_widget = QWidget()
        self.setCentralWidget(self.central_widget)
        self.layout = QHBoxLayout(self.central_widget)

        left_col = QVBoxLayout()
        center_col = QVBoxLayout()
        right_col = QVBoxLayout()
        self.layout.addLayout(left_col, stretch=4)
        self.layout.addLayout(center_col, stretch=5)
        self.layout.addLayout(right_col, stretch=3)

        # Video feed goes to left column
        left_col.addWidget(self.video_widget)
        
        # Real-time plot goes to center column
        center_col.addWidget(self.plot_widget)

        # Session params and actions go to right column
        right_col.addWidget(self.controller.gui)
        right_col.addWidget(self.session_info)
        right_col.addWidget(self.savedata_widget)
        right_col.addWidget(self.loco_params)
        right_col.addWidget(self.valve_params)
        # right_col.addWidget(self.sound_params)
        right_col.addStretch()

        # -- Initialize cameras --
        self.start_video_thread()

        # -- Initialize processing pipeline --
        self.processor = LocomotionProcessor()
        primary_worker = self.video_thread.process_workers[0] if self.video_thread.process_workers else None
        self.loco_process_worker = LocomotionProcessWorker(primary_worker, self.processor)
        self.loco_process_thread = threading.Thread(target=self.loco_process_worker.run, daemon=True)
        self.loco_process_thread.start()
        
        self.worker = LocomotionWorker(self.processor, self.loco_process_worker)

        
        # Connect signals
        self.worker.state_updated.connect(self.plot_widget.update_data)
        self.worker.point_scored.connect(self.on_point_scored)
        self.worker.goal_reached.connect(self.on_goal_reached)
        
        # Route frames into background worker thread
        self.video_thread.frame_processed.connect(self.worker.on_frame_processed)
        
        # Startup computation thread
        self.worker.start()

        # -- Audio interface --
        # self.sound_player = soundmodule.SoundPlayer()
        # self.sound_player.connect_state_machine(self.controller.state_machine)

        # -- State machine --
        self.sm = statematrix.StateMatrix(inputs=INPUTS, outputs=OUTPUTS)

        # Virtual input event offset is 2 because Goal has 2 events (Goalin, Goalout)
        virtual_event_offset = 2

        # Hardware connection
        if config.HARDWARE_INTERFACE == 'arduino':
            self.interface = arduinomodule.ArduinoInterface(inputs=ARDUINO_INPUTS, outputs=OUTPUTS, 
                                                            event_offset=virtual_event_offset,
                                                            debug=True)
            self.messagebar.collect("Connecting to Arduino...")
            self.interface.arduino_ready.connect(lambda: self.messagebar.collect("Arduino ready."))
            self.interface.arduino_error.connect(
                lambda err: self.messagebar.collect(f"Arduino error: {err}"))
        elif config.HARDWARE_INTERFACE == 'emulator':
            self.interface = emulator.EmulatorWidget(inputs=ARDUINO_INPUTS, outputs=OUTPUTS,
                                                     event_offset=virtual_event_offset)
            self.interface.show()
            
        self.interface.connect_state_machine(self.controller.state_machine)

    def _show_message(self, msg):
        self.statusBar().showMessage(str(msg))
        print(msg)

    def _uncheck_binary_mask_mode(self):
        """Turn off the VideoWidget's binary/masked-view toggle."""
        if not hasattr(self, 'video_widget') or not self.video_widget.controls_visible:
            return
        try:
            for child in self.video_widget.findChildren(QCheckBox):
                txt = child.text().lower()
                if 'binary' in txt or 'mask' in txt:
                    child.setChecked(False)
        except Exception as e:
            print(f"[Paradigm] Could not reset binary/mask toggle: {e}")

    def start_video_thread(self):
        """Spawn the background frame grabbing thread."""
        self.video_thread = videomodule.VideoThread(config.CAMERA_INDEX, mode='binary',
                                                    tracking=True)
        # Apply standard settings
        self.video_thread.set_threshold(config.DEFAULT_BLACK_THRESHOLD if hasattr(config, 'DEFAULT_BLACK_THRESHOLD') else 128)
        self.video_thread.set_minarea(config.DEFAULT_MINIMUM_AREA if hasattr(config, 'DEFAULT_MINIMUM_AREA') else 4000)
        self.video_thread.set_circular_mask(DEFAULT_MASK)
        
        self.video_widget.connect_video_thread(self.video_thread)
        
        # Connect initzone slider to custom handler
        if self.video_widget.controls_visible:
            self.video_widget.initzone_radius_slider.value_changed.connect(
                self._on_iz_radius_changed
            )
            
        self.iz_radius = DEFAULT_IZ_RADIUS_PX
        self.iz_cx = DEFAULT_MASK[0]
        self.iz_cy = DEFAULT_MASK[1]
        
        self.video_thread.frame_processed.connect(self.update_image)
        self.video_thread.start()

    def _on_iz_radius_changed(self, radius):
        self.iz_radius = float(radius)

    def update_image(self, timestamp, frame, points, contour):
        """Slot for video frame widget refresh."""
        frame_out = self._draw_overlays(frame)
        self.video_widget.display_frame(frame_out, points, contour=contour)

    def _draw_overlays(self, frame):
        """Draw the IZ circle on the (grayscale) display frame."""
        if cv2 is None or frame is None:
            return frame
        try:
            out = frame
            
            # Draw IZ
            cx = int(self.iz_cx)
            cy = int(self.iz_cy)
            r = int(self.iz_radius)
            
            # Dynamic visualization depending on goal state
            if self.worker.goal_notified:
                intensity = 255
                thickness = 3
            elif getattr(self, 'session_running', False):
                intensity = 150
                thickness = 2
            else:
                intensity = 100
                thickness = 1
                
            cv2.circle(out, (cx, cy), r, intensity, thickness)
            cv2.drawMarker(out, (cx, cy), intensity,
                           markerType=cv2.MARKER_CROSS,
                           markerSize=8, thickness=1)
            return out
        except Exception:
            return frame

    def start_session(self):
        """Callback triggered when controller starting."""
        if not self.session_running:
            session_duration = self.session_info.get_value('maxSessionDuration')
            self.controller.set_session_duration(session_duration)
            self.session_running = True

    def stop_session(self):
        """Callback triggered when controller stopping."""
        if self.session_running:
            self.session_running = False

    def update_processor_params(self):
        """Sync GUI numeric parameters with computational engine."""
        v_thresh = self.params['velocityThreshold'].get_value()
        w_min = self.params['angularVelocityMin'].get_value()
        w_max = self.params['angularVelocityMax'].get_value()
        p_thresh = int(self.params['pointThreshold'].get_value())
        growth_rate = int(self.params['growthRate'].get_value())
        shrink_rate = int(self.params['shrinkRate'].get_value())
        
        self.processor.update_contingency_params(v_thresh, w_min, w_max, p_thresh,growth_rate,shrink_rate)
        self.plot_widget.set_params(v_thresh, w_min, w_max, p_thresh)

    def prepare_sounds(self):
        """Re-generate waveforms matching adjustments."""
        # duration = self.params['soundDuration'].get_value()
        # amplitude = self.params['soundAmplitude'].get_value()
        # 
        # # Static chime when reward zone becomes unlocked
        # sound_beacon = soundmodule.Sound(duration=duration, srate=SAMPLING_RATE)
        # sound_beacon.add_tone(600, amplitude, channel='all')
        # sound_beacon.wave = soundmodule.apply_rise_fall(sound_beacon.wave, SAMPLING_RATE, 0.01, 0.01)
        # self.sound_player.set_sound(SOUND_ID_BEACON, sound_beacon)
        # 
        # # Water port reward click
        # sound_reward = soundmodule.Sound(duration=0.5, srate=SAMPLING_RATE)
        # sound_reward.add_tone(1200, amplitude, channel='all')
        # sound_reward.wave = soundmodule.apply_rise_fall(sound_reward.wave, SAMPLING_RATE, 0.01, 0.01)
        # self.sound_player.set_sound(SOUND_ID_REWARD, sound_reward)
        pass

    def on_point_scored(self, current_points):
        """Dynamically generate point-feedback beep."""
        # if not self.session_running:
        #     return
        #     
        # # Frequency scale based on points earned
        # freq = 400 + 10 * current_points
        # tick_sound = soundmodule.Sound(duration=0.06, srate=SAMPLING_RATE)
        # tick_sound.add_tone(freq, amp=0.1)
        # tick_sound.wave = soundmodule.apply_rise_fall(tick_sound.wave, SAMPLING_RATE, 0.003, 0.003)
        # 
        # # Load and play on the fly
        # self.sound_player.set_sound(SOUND_ID_TICK, tick_sound)
        # self.sound_player.play(SOUND_ID_TICK)
        pass

    def on_goal_reached(self):
        """Locomotor contingency succeeded, trigger virtual event in state machine."""
        if not self.session_running:
            return
        self.messagebar.collect("Goal threshold reached! Water ports unlocked.")
        
        # Trigger 'Goalin' virtual input index (0)
        self.controller.state_machine.process_input(0)

    def save_to_file(self):
        """Export raw logs, FSM events, parameter values, and kinematics history to HDF5."""
        subject = self.session_info.get_value('subject')
        if self.controller.current_trial > 0:
            containers = [
                self.params, self.controller, self.sm, 
                self.results, self.video_thread, self.processor
            ]
            self.savedata_widget.to_file(containers,
                                         subject=subject,
                                         paradigm=PARADIGM_NAME)
        else:
            print('No trials completed yet. Data saving skipped.')

    def prepare_next_trial(self, next_trial):
        """Compile state machine configurations for upcoming trial."""
        if next_trial > 0:
            self.params.update_history(next_trial - 1)
            self.process_results(next_trial - 1)
            print(self.controller.get_events_one_trial(next_trial - 1, use_names=True))

        # Clear buffers & flags
        self.processor.reset()
        self.worker.reset_goal()
        self.plot_widget.clear_data()
        self.update_processor_params()
        # self.prepare_sounds()

        valve_duration = self.params['valveDuration'].get_value()

        # Build State FSM Matrix
        self.sm.reset_transitions()
        
        # Wait until kinematic goal is achieved
        self.sm.add_state(name='wait_for_goal', 
                          statetimer=np.inf,
                          transitions={'Goalin': 'reward_available'},
                          outputsOff=['ValveL', 'ValveR'])
                          
        # Goal hit: sound beacon turns on, waiting for poke on either port
        self.sm.add_state(name='reward_available',
                          statetimer=15.0,  # 15s window to collect water
                          transitions={'Lin': 'reward_left', 
                                       'Rin': 'reward_right',
                                       'Tup': 'reward_timeout'},
                          integerOut=SOUND_ID_BEACON)
                          
        # Open Left Valve
        self.sm.add_state(name='reward_left', 
                          statetimer=valve_duration,
                          transitions={'Tup': 'reward_off'},
                          outputsOn=['ValveL'],
                          integerOut=SOUND_ID_REWARD)
                          
        # Open Right Valve
        self.sm.add_state(name='reward_right', 
                          statetimer=valve_duration,
                          transitions={'Tup': 'reward_off'},
                          outputsOn=['ValveR'],
                          integerOut=SOUND_ID_REWARD)
                          
        # Clean up valves
        self.sm.add_state(name='reward_off', 
                          statetimer=0,
                          transitions={'Tup': 'END'},
                          outputsOff=['ValveL', 'ValveR'])
                          
        # Reached timeout, end trial
        self.sm.add_state(name='reward_timeout', 
                          statetimer=0,
                          transitions={'Tup': 'END'},
                          outputsOff=['ValveL', 'ValveR'])

        if next_trial == 0:
            print(self.sm)
            
        self.controller.set_state_matrix(self.sm)
        self.controller.ready_to_start_trial()

    def process_results(self, trial):
        """Analyze state transitions of finalized trial to categorize outcome."""
        events_df = self.controller.get_events_one_trial(trial)
        states = events_df.next_state.values
        
        if self.sm.states['reward_left'] in states:
            outcome = self.results.labels['reward']['left']
        elif self.sm.states['reward_right'] in states:
            outcome = self.results.labels['reward']['right']
        else:
            outcome = self.results.labels['reward']['none']
            
        self.results['reward'].append(outcome)

    def closeEvent(self, event):
        """Graceful thread cleanup on window closing."""
        self.worker.quit()
        self.worker.wait()
        
        if hasattr(self, 'loco_process_worker'):
            self.loco_process_worker.stop()
            
        self.interface.close()
        self.video_thread.stop()
        super().closeEvent(event)



if __name__ == "__main__":
    (app, paradigm) = gui.create_app(Paradigm)
===
"""
Locomotor Action Space Learning Paradigm.

This paradigm requires mice to explore their locomotion "action space" (velocity
and angular velocity contingencies) to earn points and trigger water rewards,
guided by auditory feedback.

The computational work is performed asynchronously in a background thread to prevent
GUI freeze, and the results are visualized in real time.
"""

import sys
import numpy as np
from bidict import bidict
from PyQt6.QtWidgets import QWidget, QMainWindow, QHBoxLayout, QVBoxLayout, QLabel
from PyQt6.QtCore import QThread, pyqtSignal, pyqtSlot, QPointF, Qt
from PyQt6.QtGui import QPainter, QColor, QPen, QPolygonF

# Import phonotaxis framework
from phonotaxis import gui
from phonotaxis import widgets
# from phonotaxis import soundmodule
from phonotaxis import controller
from phonotaxis import arduinomodule
from phonotaxis import videomodule
from phonotaxis import statematrix
from phonotaxis import utils
from phonotaxis import emulator
from phonotaxis import savedata
from phonotaxis import config

# Import locomotor processor
from locomotion_processor import LocomotionProcessor, LocomotionStrategy
from phonotaxis.videoworkers import ProcessWorker
from phonotaxis.sharedbuffer import ResultBuffer


try:
    import cv2
except ImportError:
    cv2 = None

PARADIGM_NAME = 'locomotion_action_space'

# --- Video tracking defaults ---
DEFAULT_MASK = [320, 240, 250]
DEFAULT_IZ_RADIUS_PX = 75

# --- Sound settings ---
SAMPLING_RATE = 44100

# --- Sound IDs ---
SOUND_ID_TICK = 10     # Point increment sound
SOUND_ID_BEACON = 11   # Sound indicating reward is available
SOUND_ID_REWARD = 12   # Sound played during water delivery

# --- Inputs and Outputs ---
# Virtual input 'Goal' creates 'Goalin' and 'Goalout' (indices 0 and 1)
VIDEO_INPUTS = ['Goal']
ARDUINO_INPUTS = list(config.INPUT_PINS.keys())
INPUTS = VIDEO_INPUTS + ARDUINO_INPUTS  # Goal, L, R
OUTPUTS = list(config.OUTPUT_PINS.keys())


class LocomotionWorker(QThread):
    """
    Background worker that receives raw camera tracking coordinates,
    updates the locomotion processor, and emits thread-safe signals for the GUI.
    """
    state_updated = pyqtSignal(dict)
    point_scored = pyqtSignal(int)
    goal_reached = pyqtSignal()

    def __init__(self, processor: LocomotionProcessor, loco_strategy: LocomotionStrategy = None):
        super().__init__()
        self.processor = processor
        self.loco_strategy = loco_strategy
        self.goal_notified = False
        self.last_points = 0.0

    def reset_goal(self):
        """Reset the goal flag to allow triggering a new goal."""
        self.goal_notified = False
        self.last_points = 0.0

    @pyqtSlot(float, object, tuple, object)
    def on_frame_processed(self, timestamp: float, frame: np.ndarray, points: tuple, contour: object):
        """
        Slot connected to VideoThread's frame_processed signal.
        Processes kinematics in a thread-safe background loop.
        """
        # Extract centroid coordinates
        centroid = points[0] if points and len(points) > 0 else (-1, -1)
        
        if self.loco_strategy is not None:
            state = self.loco_strategy.get_latest_state()
            if state is None:
                return
        else:
            state = self.processor.process_frame(timestamp, centroid)
            
        points_value = state.points
        prev_pts = self.last_points
        self.last_points = points_value
        
        # Emit calculated state
        self.state_updated.emit(state.to_dict())
        
        # Check if points increased
        if points_value > prev_pts:
            self.point_scored.emit(int(points_value))
            
        # Check if threshold reached
        if points_value >= self.processor.point_threshold and not self.goal_notified:
            self.goal_notified = True
            self.goal_reached.emit()



class RealTimePlotWidget(QWidget):
    """
    High-performance real-time scrolling visualization widget using QPainter.
    Avoids high CPU overhead of Matplotlib, plotting smooth rolling metrics.
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(450, 450)
        
        # Trace buffers
        self.history_size = 300
        self.timestamps = []
        self.velocities = []
        self.angular_velocities = []
        self.points = []
        self.contingency_met = []
        
        # Copy of current thresholds
        self.v_thresh = 100.0
        self.w_min = 2.0
        self.w_max = 3.0
        self.p_thresh = 50
        
        # Modern, dark-mode aesthetics
        self.bg_color = QColor(30, 30, 36)
        self.grid_color = QColor(70, 70, 80, 120)
        self.text_color = QColor(230, 230, 240)
        
        self.color_vel = QColor(52, 152, 219)         # Tango Sky Blue
        self.color_omega = QColor(46, 204, 113)       # Chameleon Green
        self.color_pts = QColor(241, 196, 15)         # Bright Amber
        self.color_thresh = QColor(231, 76, 60, 180)   # Coral Red
        self.color_contingency = QColor(155, 89, 182, 35) # Translucent Lavender

    def set_params(self, v_thresh: float, w_min: float, w_max: float, p_thresh: int):
        """Update display boundaries dynamically."""
        self.v_thresh = v_thresh
        self.w_min = w_min
        self.w_max = w_max
        self.p_thresh = p_thresh
        self.update()

    def update_data(self, state_dict: dict):
        """Append incoming state metrics to scrolling trace."""
        self.timestamps.append(state_dict['timestamp'])
        self.velocities.append(state_dict['velocity'])
        self.angular_velocities.append(state_dict['angular_velocity'])
        self.points.append(state_dict['points'])
        self.contingency_met.append(state_dict['contingency_met'])
        
        if len(self.timestamps) > self.history_size:
            self.timestamps.pop(0)
            self.velocities.pop(0)
            self.angular_velocities.pop(0)
            self.points.pop(0)
            self.contingency_met.pop(0)
            
        self.update()

    def clear_data(self):
        """Flush plot data."""
        self.timestamps.clear()
        self.velocities.clear()
        self.angular_velocities.clear()
        self.points.clear()
        self.contingency_met.clear()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        w = self.width()
        h = self.height()
        
        # Outer card background
        painter.setBrush(self.bg_color)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(0, 0, w, h, 10.0, 10.0)
        
        # Sub-panel layout slices
        padding = 18
        plot_h = (h - 4 * padding) / 3
        
        max_vel = max(self.velocities) if self.velocities else 0.0
        max_omega = max(self.angular_velocities) if self.angular_velocities else 0.0
        max_pts = max(self.points) if self.points else 0
        
        # Draw three sub-axes
        self.draw_subplot(painter, 0, padding, w, plot_h, "Velocity", self.velocities, 
                          0.0, max(150.0, max_vel), self.color_vel, "px/s", 
                          thresh_val=self.v_thresh)
        
        self.draw_subplot(painter, 1, 2 * padding + plot_h, w, plot_h, "Angular Velocity", 
                          self.angular_velocities, 0.0, max(4.0, max_omega), 
                          self.color_omega, "rad/s", band_val=(self.w_min, self.w_max))
                          
        self.draw_subplot(painter, 2, 3 * padding + 2 * plot_h, w, plot_h, "Points Earned", 
                          self.points, 0.0, max(float(self.p_thresh), float(max_pts)), 
                          self.color_pts, "pts", thresh_val=self.p_thresh, 
                          highlight_threshold=True)

    def draw_subplot(self, painter, index, top, w, h, title, data, y_min, y_max, 
                     trace_color, units, thresh_val=None, band_val=None, 
                     highlight_threshold=False):
        left_margin = 70
        right_margin = 90
        plot_w = w - left_margin - right_margin
        
        # Border box
        painter.setPen(QPen(QColor(80, 80, 95), 1.5))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(int(left_margin), int(top), int(plot_w), int(h), 4.0, 4.0)
        
        # Horizontal middle grid
        painter.setPen(QPen(self.grid_color, 1, Qt.PenStyle.DashLine))
        painter.drawLine(int(left_margin), int(top + h/2), int(left_margin + plot_w), int(top + h/2))
        
        # Panel Title
        painter.setPen(self.text_color)
        font = painter.font()
        font.setPointSize(9)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(12, int(top + 18), title)
        
        # Current Value Display
        curr_val_str = f"0.0 {units}"
        if data:
            curr_val_str = f"{data[-1]:.1f} {units}" if not isinstance(data[-1], int) else f"{data[-1]} {units}"
            
        font.setPointSize(10)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(trace_color)
        painter.drawText(int(w - right_margin + 12), int(top + h/2 + 5), curr_val_str)
        
        # Y Axis Bounds
        painter.setPen(QColor(130, 130, 140))
        font.setPointSize(7)
        font.setBold(False)
        painter.setFont(font)
        painter.drawText(12, int(top + h - 5), f"{y_min:.1f}")
        painter.drawText(12, int(top + 12), f"{y_max:.1f}")
        
        y_range = y_max - y_min
        if y_range <= 0.0:
            y_range = 1.0
            
        def to_y_pixel(val):
            frac = (val - y_min) / y_range
            frac = max(0.0, min(1.0, frac))
            return top + h - (frac * h)
            
        # Draw threshold boundary
        if thresh_val is not None:
            y_py = to_y_pixel(thresh_val)
            if highlight_threshold and data and data[-1] >= thresh_val:
                painter.setPen(QPen(QColor(46, 204, 113, 200), 2))  # Glowing green success line
            else:
                painter.setPen(QPen(self.color_thresh, 1, Qt.PenStyle.DashDotLine))
            painter.drawLine(int(left_margin), int(y_py), int(left_margin + plot_w), int(y_py))
            
        # Draw contingency target band
        if band_val is not None:
            y_low = to_y_pixel(band_val[0])
            y_high = to_y_pixel(band_val[1])
            painter.setBrush(self.color_contingency)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRect(int(left_margin), int(y_high), int(plot_w), int(y_low - y_high))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            
        # Draw trace line
        if len(data) > 1:
            poly = QPolygonF()
            n = len(data)
            for i in range(n):
                frac_x = i / (self.history_size - 1)
                px = left_margin + frac_x * plot_w
                py = to_y_pixel(data[i])
                poly.append(QPointF(px, py))
                
            painter.setPen(QPen(trace_color, 2))
            painter.drawPolyline(poly)


class Paradigm(QMainWindow):
    """
    Main Paradigm subclass managing the locomotor learning task session.
    """
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Locomotor Action Space Paradigm")
        self.setWindowIcon(gui.create_icon())
        self.name = PARADIGM_NAME

        # -- Connect status logger --
        self.messagebar = gui.Messenger()
        self.messagebar.timed_message.connect(self._show_message)
        self.messagebar.collect('Locomotor Action Space Paradigm initialized')

        # -- Core state objects --
        self.session_running = False
        self.controller = controller.SessionController(debug=False)
        
        # Tracking video display widgetf
        self.video_widget = widgets.VideoWidget(
            controls=True, 
            threshold=config.DEFAULT_BLACK_THRESHOLD if hasattr(config, 'DEFAULT_BLACK_THRESHOLD') else 128,
            minarea=config.DEFAULT_MINIMUM_AREA if hasattr(config, 'DEFAULT_MINIMUM_AREA') else 4000,
            initzone_radius=DEFAULT_IZ_RADIUS_PX,
            mask_radius=DEFAULT_MASK[2]
        )
        self._uncheck_binary_mask_mode()
        self.savedata_widget = savedata.SaveData(datadir=config.DATA_PATH)

        # Real-time data visualization
        self.plot_widget = RealTimePlotWidget()

        # Connect controller signals
        self.controller.session_started.connect(self.start_session)
        self.controller.session_stopped.connect(self.stop_session)
        self.controller.prepare_next_trial.connect(self.prepare_next_trial)
        self.controller.log_message.connect(self.messagebar.collect)
        self.savedata_widget.button.clicked.connect(self.save_to_file)
        self.savedata_widget.log_message.connect(self.messagebar.collect)

        # -- Trial metrics choices container --
        self.results = utils.EnumContainer()
        self.results.labels['reward'] = bidict({'none': 0, 'left': 1, 'right': 2})
        self.results['reward'] = []

        # -- Parameters Container --
        self.session_info = widgets.SessionInfo()
        self.session_info.set_values({
            'subject': 'subject000',
            'trainer': '',
            'maxSessionDuration': float('inf'),
            'maxTrials': float('inf')
        })

        # Locomotor parameters
        self.params = gui.Container()
        self.params['velocityThreshold'] = gui.NumericParam('Velocity threshold', value=100.0, units='px/s',
                                                            group='Locomotion params')
        self.params['angularVelocityMin'] = gui.NumericParam('Angular velocity min', value=2.0, units='rad/s',
                                                            group='Locomotion params')
        self.params['angularVelocityMax'] = gui.NumericParam('Angular velocity max', value=3.0, units='rad/s',
                                                            group='Locomotion params')
        self.params['pointThreshold'] = gui.NumericParam('Point threshold', value=50, units='pts',
                                                            group='Locomotion params')
        self.params['growthRate'] = gui.NumericParam('Growth rate', value=300, units = 'pts/s',
                                                     group='Locomotion params')
        self.params['shrinkRate'] = gui.NumericParam('Shrink rate', value=100, units='pts/s',
                                                      group='Locomotion params')
        self.loco_params = self.params.layout_group('Locomotion params')
        
        # Audio parameters
        # self.params['soundDuration'] = gui.NumericParam('Sound duration', value=0.4, units='s',
        #                                                 group='Sound params')
        # self.params['soundAmplitude'] = gui.NumericParam('Sound amplitude', value=0.5, units='0-1',
        #                                                 group='Sound params')
        # self.sound_params = self.params.layout_group('Sound params')

        # Valve parameters
        self.params['valveDuration'] = gui.NumericParam('Valve duration', value=0.1, units='s', 
                                                        group='Valve params')
        self.valve_params = self.params.layout_group('Valve params')

        # -- Setup layout --
        self.central_widget = QWidget()
        self.setCentralWidget(self.central_widget)
        self.layout = QHBoxLayout(self.central_widget)

        left_col = QVBoxLayout()
        center_col = QVBoxLayout()
        right_col = QVBoxLayout()
        self.layout.addLayout(left_col, stretch=4)
        self.layout.addLayout(center_col, stretch=5)
        self.layout.addLayout(right_col, stretch=3)

        # Video feed goes to left column
        left_col.addWidget(self.video_widget)
        
        # Real-time plot goes to center column
        center_col.addWidget(self.plot_widget)

        # Session params and actions go to right column
        right_col.addWidget(self.controller.gui)
        right_col.addWidget(self.session_info)
        right_col.addWidget(self.savedata_widget)
        right_col.addWidget(self.loco_params)
        right_col.addWidget(self.valve_params)
        # right_col.addWidget(self.sound_params)
        right_col.addStretch()

        # -- Initialize cameras --
        self.start_video_thread()

        # -- Initialize processing pipeline --
        self.processor = LocomotionProcessor()
        self.loco_strategy = LocomotionStrategy(self.processor)
        
        # Create a bus-driven ProcessWorker for locomotion analysis
        loco_result_buffer = ResultBuffer()
        self.loco_process_worker = ProcessWorker(
            strategy=self.loco_strategy,
            result_buffer=loco_result_buffer,
            name='locomotion',
            bus=self.video_thread.result_bus,
            subscribe_to='contour_tracker',
        )
        self.video_thread.add_process_worker(self.loco_process_worker)
        
        self.worker = LocomotionWorker(self.processor, self.loco_strategy)

        
        # Connect signals
        self.worker.state_updated.connect(self.plot_widget.update_data)
        self.worker.point_scored.connect(self.on_point_scored)
        self.worker.goal_reached.connect(self.on_goal_reached)
        
        # Route frames into background worker thread
        self.video_thread.frame_processed.connect(self.worker.on_frame_processed)
        
        # Startup computation thread
        self.worker.start()

        # -- Audio interface --
        # self.sound_player = soundmodule.SoundPlayer()
        # self.sound_player.connect_state_machine(self.controller.state_machine)

        # -- State machine --
        self.sm = statematrix.StateMatrix(inputs=INPUTS, outputs=OUTPUTS)

        # Virtual input event offset is 2 because Goal has 2 events (Goalin, Goalout)
        virtual_event_offset = 2

        # Hardware connection
        if config.HARDWARE_INTERFACE == 'arduino':
            self.interface = arduinomodule.ArduinoInterface(inputs=ARDUINO_INPUTS, outputs=OUTPUTS, 
                                                            event_offset=virtual_event_offset,
                                                            debug=True)
            self.messagebar.collect("Connecting to Arduino...")
            self.interface.arduino_ready.connect(lambda: self.messagebar.collect("Arduino ready."))
            self.interface.arduino_error.connect(
                lambda err: self.messagebar.collect(f"Arduino error: {err}"))
        elif config.HARDWARE_INTERFACE == 'emulator':
            self.interface = emulator.EmulatorWidget(inputs=ARDUINO_INPUTS, outputs=OUTPUTS,
                                                     event_offset=virtual_event_offset)
            self.interface.show()
            
        self.interface.connect_state_machine(self.controller.state_machine)

    def _show_message(self, msg):
        self.statusBar().showMessage(str(msg))
        print(msg)

    def _uncheck_binary_mask_mode(self):
        """Turn off the VideoWidget's binary/masked-view toggle."""
        if not hasattr(self, 'video_widget') or not self.video_widget.controls_visible:
            return
        try:
            for child in self.video_widget.findChildren(QCheckBox):
                txt = child.text().lower()
                if 'binary' in txt or 'mask' in txt:
                    child.setChecked(False)
        except Exception as e:
            print(f"[Paradigm] Could not reset binary/mask toggle: {e}")

    def start_video_thread(self):
        """Spawn the background frame grabbing thread."""
        self.video_thread = videomodule.VideoThread(config.CAMERA_INDEX, mode='binary',
                                                    tracking=True)
        # Apply standard settings
        self.video_thread.set_threshold(config.DEFAULT_BLACK_THRESHOLD if hasattr(config, 'DEFAULT_BLACK_THRESHOLD') else 128)
        self.video_thread.set_minarea(config.DEFAULT_MINIMUM_AREA if hasattr(config, 'DEFAULT_MINIMUM_AREA') else 4000)
        self.video_thread.set_circular_mask(DEFAULT_MASK)
        
        self.video_widget.connect_video_thread(self.video_thread)
        
        # Connect initzone slider to custom handler
        if self.video_widget.controls_visible:
            self.video_widget.initzone_radius_slider.value_changed.connect(
                self._on_iz_radius_changed
            )
            
        self.iz_radius = DEFAULT_IZ_RADIUS_PX
        self.iz_cx = DEFAULT_MASK[0]
        self.iz_cy = DEFAULT_MASK[1]
        
        self.video_thread.frame_processed.connect(self.update_image)
        self.video_thread.start()

    def _on_iz_radius_changed(self, radius):
        self.iz_radius = float(radius)

    def update_image(self, timestamp, frame, points, contour):
        """Slot for video frame widget refresh."""
        frame_out = self._draw_overlays(frame)
        self.video_widget.display_frame(frame_out, points, contour=contour)

    def _draw_overlays(self, frame):
        """Draw the IZ circle on the (grayscale) display frame."""
        if cv2 is None or frame is None:
            return frame
        try:
            out = frame
            
            # Draw IZ
            cx = int(self.iz_cx)
            cy = int(self.iz_cy)
            r = int(self.iz_radius)
            
            # Dynamic visualization depending on goal state
            if self.worker.goal_notified:
                intensity = 255
                thickness = 3
            elif getattr(self, 'session_running', False):
                intensity = 150
                thickness = 2
            else:
                intensity = 100
                thickness = 1
                
            cv2.circle(out, (cx, cy), r, intensity, thickness)
            cv2.drawMarker(out, (cx, cy), intensity,
                           markerType=cv2.MARKER_CROSS,
                           markerSize=8, thickness=1)
            return out
        except Exception:
            return frame

    def start_session(self):
        """Callback triggered when controller starting."""
        if not self.session_running:
            session_duration = self.session_info.get_value('maxSessionDuration')
            self.controller.set_session_duration(session_duration)
            self.session_running = True

    def stop_session(self):
        """Callback triggered when controller stopping."""
        if self.session_running:
            self.session_running = False

    def update_processor_params(self):
        """Sync GUI numeric parameters with computational engine."""
        v_thresh = self.params['velocityThreshold'].get_value()
        w_min = self.params['angularVelocityMin'].get_value()
        w_max = self.params['angularVelocityMax'].get_value()
        p_thresh = int(self.params['pointThreshold'].get_value())
        growth_rate = int(self.params['growthRate'].get_value())
        shrink_rate = int(self.params['shrinkRate'].get_value())
        
        self.processor.update_contingency_params(v_thresh, w_min, w_max, p_thresh,growth_rate,shrink_rate)
        self.plot_widget.set_params(v_thresh, w_min, w_max, p_thresh)

    def prepare_sounds(self):
        """Re-generate waveforms matching adjustments."""
        # duration = self.params['soundDuration'].get_value()
        # amplitude = self.params['soundAmplitude'].get_value()
        # 
        # # Static chime when reward zone becomes unlocked
        # sound_beacon = soundmodule.Sound(duration=duration, srate=SAMPLING_RATE)
        # sound_beacon.add_tone(600, amplitude, channel='all')
        # sound_beacon.wave = soundmodule.apply_rise_fall(sound_beacon.wave, SAMPLING_RATE, 0.01, 0.01)
        # self.sound_player.set_sound(SOUND_ID_BEACON, sound_beacon)
        # 
        # # Water port reward click
        # sound_reward = soundmodule.Sound(duration=0.5, srate=SAMPLING_RATE)
        # sound_reward.add_tone(1200, amplitude, channel='all')
        # sound_reward.wave = soundmodule.apply_rise_fall(sound_reward.wave, SAMPLING_RATE, 0.01, 0.01)
        # self.sound_player.set_sound(SOUND_ID_REWARD, sound_reward)
        pass

    def on_point_scored(self, current_points):
        """Dynamically generate point-feedback beep."""
        # if not self.session_running:
        #     return
        #     
        # # Frequency scale based on points earned
        # freq = 400 + 10 * current_points
        # tick_sound = soundmodule.Sound(duration=0.06, srate=SAMPLING_RATE)
        # tick_sound.add_tone(freq, amp=0.1)
        # tick_sound.wave = soundmodule.apply_rise_fall(tick_sound.wave, SAMPLING_RATE, 0.003, 0.003)
        # 
        # # Load and play on the fly
        # self.sound_player.set_sound(SOUND_ID_TICK, tick_sound)
        # self.sound_player.play(SOUND_ID_TICK)
        pass

    def on_goal_reached(self):
        """Locomotor contingency succeeded, trigger virtual event in state machine."""
        if not self.session_running:
            return
        self.messagebar.collect("Goal threshold reached! Water ports unlocked.")
        
        # Trigger 'Goalin' virtual input index (0)
        self.controller.state_machine.process_input(0)

    def save_to_file(self):
        """Export raw logs, FSM events, parameter values, and kinematics history to HDF5."""
        subject = self.session_info.get_value('subject')
        if self.controller.current_trial > 0:
            containers = [
                self.params, self.controller, self.sm, 
                self.results, self.video_thread, self.processor
            ]
            self.savedata_widget.to_file(containers,
                                         subject=subject,
                                         paradigm=PARADIGM_NAME)
        else:
            print('No trials completed yet. Data saving skipped.')

    def prepare_next_trial(self, next_trial):
        """Compile state machine configurations for upcoming trial."""
        if next_trial > 0:
            self.params.update_history(next_trial - 1)
            self.process_results(next_trial - 1)
            print(self.controller.get_events_one_trial(next_trial - 1, use_names=True))

        # Clear buffers & flags
        self.processor.reset()
        self.worker.reset_goal()
        self.plot_widget.clear_data()
        self.update_processor_params()
        # self.prepare_sounds()

        valve_duration = self.params['valveDuration'].get_value()

        # Build State FSM Matrix
        self.sm.reset_transitions()
        
        # Wait until kinematic goal is achieved
        self.sm.add_state(name='wait_for_goal', 
                          statetimer=np.inf,
                          transitions={'Goalin': 'reward_available'},
                          outputsOff=['ValveL', 'ValveR'])
                          
        # Goal hit: sound beacon turns on, waiting for poke on either port
        self.sm.add_state(name='reward_available',
                          statetimer=15.0,  # 15s window to collect water
                          transitions={'Lin': 'reward_left', 
                                       'Rin': 'reward_right',
                                       'Tup': 'reward_timeout'},
                          integerOut=SOUND_ID_BEACON)
                          
        # Open Left Valve
        self.sm.add_state(name='reward_left', 
                          statetimer=valve_duration,
                          transitions={'Tup': 'reward_off'},
                          outputsOn=['ValveL'],
                          integerOut=SOUND_ID_REWARD)
                          
        # Open Right Valve
        self.sm.add_state(name='reward_right', 
                          statetimer=valve_duration,
                          transitions={'Tup': 'reward_off'},
                          outputsOn=['ValveR'],
                          integerOut=SOUND_ID_REWARD)
                          
        # Clean up valves
        self.sm.add_state(name='reward_off', 
                          statetimer=0,
                          transitions={'Tup': 'END'},
                          outputsOff=['ValveL', 'ValveR'])
                          
        # Reached timeout, end trial
        self.sm.add_state(name='reward_timeout', 
                          statetimer=0,
                          transitions={'Tup': 'END'},
                          outputsOff=['ValveL', 'ValveR'])

        if next_trial == 0:
            print(self.sm)
            
        self.controller.set_state_matrix(self.sm)
        self.controller.ready_to_start_trial()

    def process_results(self, trial):
        """Analyze state transitions of finalized trial to categorize outcome."""
        events_df = self.controller.get_events_one_trial(trial)
        states = events_df.next_state.values
        
        if self.sm.states['reward_left'] in states:
            outcome = self.results.labels['reward']['left']
        elif self.sm.states['reward_right'] in states:
            outcome = self.results.labels['reward']['right']
        else:
            outcome = self.results.labels['reward']['none']
            
        self.results['reward'].append(outcome)

    def closeEvent(self, event):
        """Graceful thread cleanup on window closing."""
        self.worker.quit()
        self.worker.wait()
            
        self.interface.close()
        self.video_thread.stop()
        super().closeEvent(event)



if __name__ == "__main__":
    (app, paradigm) = gui.create_app(Paradigm)
```

- Pipeline setup uses `LocomotionStrategy` + generic `ProcessWorker` with `bus=result_bus, subscribe_to='contour_tracker'`
- No more manual `threading.Thread` management — `VideoThread.add_process_worker()` handles it
- `closeEvent` simplified (no separate worker stop needed)

#### [test_videothread.py](file:///home/jaralab/src/phonotaxis/tests/test_videothread.py)

```diff:test_videothread.py
import pytest
import numpy as np
import time
from phonotaxis.sharedbuffer import SharedFrameBuffer, ResultBuffer
from phonotaxis.videoworkers import ProcessWorker

def test_shared_frame_buffer_write_read():
    buf = SharedFrameBuffer(3, (10, 10))
    frame1 = np.ones((10, 10), dtype=np.uint8)
    
    buf.try_write(1.0, frame1)
    
    res = buf.try_read()
    assert res is not None
    ts, f = res
    assert ts == 1.0
    assert np.array_equal(f, frame1)

def test_shared_frame_buffer_overflow():
    buf = SharedFrameBuffer(2, (10, 10))
    
    buf.try_write(1.0, np.ones((10, 10), dtype=np.uint8) * 1)
    buf.try_write(2.0, np.ones((10, 10), dtype=np.uint8) * 2)
    buf.try_write(3.0, np.ones((10, 10), dtype=np.uint8) * 3)
    
    # Oldest (1.0) should be overwritten, so we read 2.0 then 3.0
    res1 = buf.try_read()
    assert res1[0] == 2.0
    res2 = buf.try_read()
    assert res2[0] == 3.0
    assert buf.try_read() is None

def test_process_worker_process_frame():
    buf = SharedFrameBuffer(1, (100, 100))
    res_buf = ResultBuffer()
    worker = ProcessWorker(buf, res_buf, threshold=128, minarea=10, tracking=True)
    
    # Create a frame with a black square in the middle
    frame = np.ones((100, 100), dtype=np.uint8) * 255
    frame[40:60, 40:60] = 0
    
    processed, points, contour = worker.process_frame(frame)
    
    assert points != ((-1,-1),)
    # the centroid should be near 50, 50
    assert abs(points[0][0] - 50) < 5
    assert abs(points[0][1] - 50) < 5
    assert contour is not None
===
import pytest
import numpy as np
import time
import queue
from phonotaxis.sharedbuffer import SharedFrameBuffer, ResultBuffer
from phonotaxis.videoworkers import ProcessWorker, ContourTracker
from phonotaxis.resultbus import WorkerResult, ResultBus

# ---------------------------------------------------------------------------
# SharedFrameBuffer tests
# ---------------------------------------------------------------------------

def test_shared_frame_buffer_write_read():
    buf = SharedFrameBuffer(3, (10, 10))
    frame1 = np.ones((10, 10), dtype=np.uint8)
    
    buf.try_write(1.0, frame1)
    
    res = buf.try_read()
    assert res is not None
    ts, f = res
    assert ts == 1.0
    assert np.array_equal(f, frame1)

def test_shared_frame_buffer_overflow():
    buf = SharedFrameBuffer(2, (10, 10))
    
    buf.try_write(1.0, np.ones((10, 10), dtype=np.uint8) * 1)
    buf.try_write(2.0, np.ones((10, 10), dtype=np.uint8) * 2)
    buf.try_write(3.0, np.ones((10, 10), dtype=np.uint8) * 3)
    
    # Oldest (1.0) should be overwritten, so we read 2.0 then 3.0
    res1 = buf.try_read()
    assert res1[0] == 2.0
    res2 = buf.try_read()
    assert res2[0] == 3.0
    assert buf.try_read() is None

# ---------------------------------------------------------------------------
# ContourTracker tests
# ---------------------------------------------------------------------------

def test_contour_tracker_process_frame():
    tracker = ContourTracker(threshold=128, minarea=10, tracking=True)
    
    # Create a frame with a black square in the middle
    frame = np.ones((100, 100), dtype=np.uint8) * 255
    frame[40:60, 40:60] = 0
    
    result = tracker(0.0, frame)
    
    assert isinstance(result, dict)
    assert result['points'] != ((-1,-1),)
    # the centroid should be near 50, 50
    assert abs(result['points'][0][0] - 50) < 5
    assert abs(result['points'][0][1] - 50) < 5
    assert result['contour'] is not None
    assert 'orientations' in result

def test_contour_tracker_no_tracking():
    tracker = ContourTracker(threshold=128, minarea=10, tracking=False)
    frame = np.ones((100, 100), dtype=np.uint8) * 255
    
    result = tracker(0.0, frame)
    
    assert result['points'] == ()
    assert result['contour'] is None

def test_contour_tracker_mask():
    tracker = ContourTracker(threshold=128, minarea=10, tracking=True)
    tracker.set_circular_mask([50, 50, 10])
    assert tracker.mask_enabled is True
    assert tracker.mask_coords == [50, 50, 10]
    
    tracker.disable_mask()
    assert tracker.mask_enabled is False
    assert tracker.mask_coords is None

# ---------------------------------------------------------------------------
# ResultBuffer tests (with WorkerResult)
# ---------------------------------------------------------------------------

def test_result_buffer_worker_result():
    buf = ResultBuffer()
    
    wr = WorkerResult(
        timestamp=1.0,
        data={'points': ((50, 50),), 'contour': None},
        worker_name='test_worker',
    )
    buf.try_write_result(wr)
    
    res = buf.try_read_result()
    assert res is not None
    assert isinstance(res, WorkerResult)
    assert res.timestamp == 1.0
    assert res.data['points'] == ((50, 50),)
    assert res.worker_name == 'test_worker'
    
    # Buffer should be empty now
    assert buf.try_read_result() is None

# ---------------------------------------------------------------------------
# ResultBus tests
# ---------------------------------------------------------------------------

def test_result_bus_pub_sub():
    bus = ResultBus()
    q = bus.subscribe('tracker')
    
    wr = WorkerResult(timestamp=1.0, data={'x': 10}, worker_name='tracker')
    bus.publish(wr)
    
    msg = q.get(timeout=1.0)
    assert msg.timestamp == 1.0
    assert msg.data['x'] == 10

def test_result_bus_multiple_subscribers():
    bus = ResultBus()
    q1 = bus.subscribe('tracker')
    q2 = bus.subscribe('tracker')
    
    wr = WorkerResult(timestamp=2.0, data={'y': 20}, worker_name='tracker')
    bus.publish(wr)
    
    msg1 = q1.get(timeout=1.0)
    msg2 = q2.get(timeout=1.0)
    assert msg1.timestamp == 2.0
    assert msg2.timestamp == 2.0

def test_result_bus_drop_oldest():
    bus = ResultBus()
    q = bus.subscribe('tracker', maxsize=2)
    
    # Fill the queue
    bus.publish(WorkerResult(timestamp=1.0, data={}, worker_name='tracker'))
    bus.publish(WorkerResult(timestamp=2.0, data={}, worker_name='tracker'))
    # This should drop timestamp=1.0
    bus.publish(WorkerResult(timestamp=3.0, data={}, worker_name='tracker'))
    
    msg1 = q.get(timeout=1.0)
    msg2 = q.get(timeout=1.0)
    assert msg1.timestamp == 2.0
    assert msg2.timestamp == 3.0
    assert q.empty()

def test_result_bus_no_subscribers():
    """Publishing with no subscribers should not raise."""
    bus = ResultBus()
    wr = WorkerResult(timestamp=1.0, data={}, worker_name='nobody')
    bus.publish(wr)  # Should be a no-op

# ---------------------------------------------------------------------------
# Generic ProcessWorker tests
# ---------------------------------------------------------------------------

def test_process_worker_frame_mode():
    """Verify generic worker reads from buffer, calls strategy, writes result."""
    buf = SharedFrameBuffer(4, (10, 10))
    res_buf = ResultBuffer()
    
    # Simple strategy that returns a dict
    def strategy(timestamp, frame):
        return {'mean': float(np.mean(frame))}
    
    worker = ProcessWorker(
        strategy=strategy,
        result_buffer=res_buf,
        name='test',
        raw_buffer=buf,
    )
    
    # Write a frame
    frame = np.ones((10, 10), dtype=np.uint8) * 42
    buf.try_write(1.0, frame)
    
    # Run worker in a thread, let it process one frame, then stop
    import threading
    t = threading.Thread(target=worker.run, daemon=True)
    t.start()
    
    # Give it time to process
    time.sleep(0.2)
    worker.stop()
    t.join(timeout=2.0)
    
    result = res_buf.try_read_result()
    assert result is not None
    assert result.timestamp == 1.0
    assert result.data['mean'] == 42.0
    assert result.worker_name == 'test'

def test_process_worker_bus_mode():
    """Verify generic worker subscribes to bus and processes messages."""
    bus = ResultBus()
    res_buf = ResultBuffer()
    
    # Strategy that doubles the 'value' field
    def strategy(msg):
        return {'doubled': msg.data['value'] * 2}
    
    worker = ProcessWorker(
        strategy=strategy,
        result_buffer=res_buf,
        name='doubler',
        bus=bus,
        subscribe_to='upstream',
    )
    
    import threading
    t = threading.Thread(target=worker.run, daemon=True)
    t.start()
    
    # Publish an upstream result
    bus.publish(WorkerResult(timestamp=5.0, data={'value': 7}, worker_name='upstream'))
    
    time.sleep(0.2)
    worker.stop()
    t.join(timeout=2.0)
    
    result = res_buf.try_read_result()
    assert result is not None
    assert result.data['doubled'] == 14
    assert result.worker_name == 'doubler'

def test_process_worker_publishes_to_bus():
    """Verify worker publishes its own results to a downstream bus."""
    in_buf = SharedFrameBuffer(4, (10, 10))
    res_buf = ResultBuffer()
    out_bus = ResultBus()
    
    # Subscribe before worker starts
    downstream_q = out_bus.subscribe('publisher')
    
    def strategy(timestamp, frame):
        return {'sum': int(np.sum(frame))}
    
    worker = ProcessWorker(
        strategy=strategy,
        result_buffer=res_buf,
        name='publisher',
        raw_buffer=in_buf,
        publish_to_bus=out_bus,
    )
    
    frame = np.ones((10, 10), dtype=np.uint8) * 3
    in_buf.try_write(2.0, frame)
    
    import threading
    t = threading.Thread(target=worker.run, daemon=True)
    t.start()
    
    time.sleep(0.2)
    worker.stop()
    t.join(timeout=2.0)
    
    # Check the bus received the result
    assert not downstream_q.empty()
    msg = downstream_q.get(timeout=1.0)
    assert msg.timestamp == 2.0
    assert msg.data['sum'] == 300  # 10*10*3

def test_worker_result_dataclass():
    """Verify WorkerResult fields."""
    wr = WorkerResult(timestamp=1.5, data={'a': 1}, worker_name='w')
    assert wr.timestamp == 1.5
    assert wr.data == {'a': 1}
    assert wr.worker_name == 'w'

```

New tests added:
- `test_contour_tracker_process_frame` / `test_contour_tracker_no_tracking` / `test_contour_tracker_mask`
- `test_result_buffer_worker_result`
- `test_result_bus_pub_sub` / `test_result_bus_multiple_subscribers` / `test_result_bus_drop_oldest` / `test_result_bus_no_subscribers`
- `test_process_worker_frame_mode` / `test_process_worker_bus_mode` / `test_process_worker_publishes_to_bus`
- `test_worker_result_dataclass`

---

## Validation

```
155 passed in 1.05s
```

All tests pass. The `test_controller.py` collection error is a pre-existing missing `pytestqt` dependency, unrelated to these changes.

## Architecture Diagram

```mermaid
graph LR
    subgraph "CaptureWorker"
        CAP[cv2.read] --> B1[raw_buffer]
        CAP --> BR[record_buffer]
    end

    subgraph "ProcessWorker: contour_tracker"
        B1 --> CT["strategy=ContourTracker()"]
        CT --> RB1[result_buffer]
        RB1 -.-> BUS["ResultBus"]
    end

    subgraph "ProcessWorker: locomotion"
        BUS -.->|subscribe| LS["strategy=LocomotionStrategy()"]
        LS --> RB2[result_buffer]
    end

    subgraph "RecordWorker"
        BR --> RW[FFMPEG]
    end

    subgraph "VideoThread coordinator"
        RB1 --> VT[emit frame_processed]
        RB2 --> VT
    end
```

## How to Add a New Analysis Stage

```python
# 1. Define a strategy callable
class MyAnalysis:
    def __call__(self, msg: WorkerResult) -> dict:
        centroid = msg.data['points'][0]
        return {'my_metric': compute(centroid)}

# 2. Wire it up
from phonotaxis.videoworkers import ProcessWorker
from phonotaxis.sharedbuffer import ResultBuffer

worker = ProcessWorker(
    strategy=MyAnalysis(),
    result_buffer=ResultBuffer(),
    name='my_analysis',
    bus=video_thread.result_bus,
    subscribe_to='contour_tracker',
)
video_thread.add_process_worker(worker)
```

No subclassing, no buffer plumbing, no thread management needed.
