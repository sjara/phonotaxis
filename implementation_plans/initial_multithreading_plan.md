# Refactor VideoThread into a Multi-Threaded Pipeline

## Problem

The current [VideoThread](file:///home/jaralab/src/phonotaxis/phonotaxis/videomodule.py#L21-L518) runs capture, frame processing (masking, thresholding, contour detection), video recording, tracking-data accumulation, and Qt signal emission **all in a single loop** (lines 277–303). As more sophisticated real-time analysis is added (e.g., pose estimation, multi-ROI classification), this serial pipeline will bottleneck on the slowest stage—frames will be dropped or processing will lag behind real-time.

## Goals

1. **Split the pipeline** into independent threads: capture → process → record/display.
2. **Share data across threads** via lock-free ring buffers.
3. **Structure for Cython readiness**: keep worker logic in plain-Python/NumPy classes with typed attributes, no Qt dependencies inside workers, so they can be converted to `cdef class` definitions later with minimal changes.
4. **Preserve the existing public API** (`VideoThread`, `VideoInterface`, `VideoWidget`, paradigm scripts) so downstream code continues to work without modification.

## Architecture Overview

```mermaid
graph LR
    subgraph "CaptureWorker (Thread 1, elevated priority)"
        A[cv2.VideoCapture.read<br/>mono camera] --> B[raw_buffer]
        A --> B2[record_buffer]
        A --> B3[raw_buffer_N...]
    end
    subgraph "ProcessWorker 1 (Thread 2) – contour tracking"
        B --> C[apply_mask + threshold + contours]
        C --> D[result_buffer_1]
    end
    subgraph "ProcessWorker N (Thread N) – e.g. pose estimation"
        B3 --> C2[custom analysis]
        C2 --> D2[result_buffer_N]
    end
    subgraph "RecordWorker (Thread 3)"
        B2 --> E[FFMPEG GPU-accelerated write]
    end
    subgraph "VideoThread (Qt Thread - coordinator)"
        D --> F[emit frame_processed signal]
        D2 --> F
        F --> G[store_tracking_data]
    end
```

**Key idea**: The `CaptureWorker` **fans out** each frame to multiple `SharedFrameBuffer` instances — one per `ProcessWorker`, plus one for `RecordWorker`. Each worker is a plain Python class with a `run()` loop (no Qt dependencies) so it can later be compiled as a Cython `cdef class`. The Qt-facing `VideoThread` becomes a thin coordinator that drains result buffers, emits signals, and manages lifecycle.

**Mono camera**: The camera produces grayscale frames. The capture worker writes grayscale data to all buffers. Recording writes the raw mono frames.

**Fan-out**: Adding a new analysis stage is as simple as creating a new `ProcessWorker` subclass and adding it to the worker list — the coordinator automatically creates a buffer and thread for it.

---

## User Review Required

> [!IMPORTANT]
> **GIL implications**: Python's GIL means CPU-bound threads do not achieve true parallelism. This pipeline will still benefit from concurrency because:
> - `cv2.VideoCapture.read()` releases the GIL during I/O.
> - `cv2.VideoWriter.write()` releases the GIL during I/O.
> - Most OpenCV/NumPy operations (threshold, findContours, moments) release the GIL internally.
> - The capture thread won't stall waiting for processing to finish—it can buffer ahead.
>
> If profiling later shows GIL contention on the process stage, the Cython conversion (replacing `ProcessWorker` with a `cdef class` using `nogil` blocks) will remove that bottleneck entirely.

> [!WARNING]
> **Frame drop policy**: When a process worker falls behind the capture worker, the ring buffer uses **overwrite semantics**—the oldest unprocessed frame is silently dropped. This is standard for real-time video. Each ProcessWorker has its own buffer, so a slow plugin won't cause other workers to drop frames.

## Resolved Design Decisions

1. **Mono camera**: The camera produces grayscale frames. Recording writes raw mono frames — no BGR conversion needed.
2. **Recording backend**: `RecordWorker` will use **FFMPEG subprocess** (GPU-accelerated via NVENC/VAAPI) instead of `cv2.VideoWriter` with fourCC. This is a significant improvement for recording throughput.
3. **Capture thread priority**: Runs at `QThread.Priority.HighPriority`.
4. **Fan-out topology**: The `CaptureWorker` fans out to N `SharedFrameBuffer` instances. Multiple `ProcessWorker` subclasses can run in parallel (e.g., contour tracking + pose estimation). Each gets its own buffer and thread.
5. **Buffer depth**: 8 frames default (~133 ms at 60 FPS).

---

## Proposed Changes

### SharedFrameBuffer – new internal class

#### [NEW] [sharedbuffer.py](file:///home/jaralab/src/phonotaxis/phonotaxis/sharedbuffer.py)

A lock-free (single-producer/single-consumer) ring buffer for passing frames between threads. This is the core shared-data primitive.

```python
class SharedFrameBuffer:
    """
    SPSC ring buffer for numpy frames.
    
    Designed for Cython conversion: all attributes are typed,
    no Qt dependencies, uses threading.Event for signaling.
    """
    def __init__(self, capacity: int, frame_shape: tuple, dtype=np.uint8):
        ...
    
    def try_write(self, timestamp: float, frame: np.ndarray) -> bool:
        """Non-blocking write. Returns False if buffer is full (frame dropped)."""
        ...
    
    def try_read(self) -> Optional[Tuple[float, np.ndarray]]:
        """Non-blocking read. Returns None if buffer is empty."""
        ...
    
    def read_blocking(self, timeout: float = 0.1) -> Optional[Tuple[float, np.ndarray]]:
        """Blocking read with timeout, uses threading.Event."""
        ...
```

**Cython readiness**: All attributes (`_buffer`, `_timestamps`, `_write_idx`, `_read_idx`, `_capacity`) will be simple typed fields. The class uses `threading.Event` (not Qt signals) so it can be compiled with `cdef class` and `nogil` sections.

---

### Worker classes – new internal module

#### [NEW] [videoworkers.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videoworkers.py)

Contains the three worker classes. Each is a plain Python class (no QThread, no Qt imports) with a `run()` method designed to execute in a `threading.Thread`.

##### CaptureWorker
```python
class CaptureWorker:
    """Reads frames from cv2.VideoCapture, fans out to multiple buffers."""
    def __init__(self, cap: cv2.VideoCapture,
                 process_buffers: List[SharedFrameBuffer],
                 record_buffer: SharedFrameBuffer):
        self.running: bool = True  # typed for cython
        self.recording: bool = False
        self.process_buffers: list = process_buffers  # fan-out to N workers
        ...
    def run(self):
        while self.running:
            ret, frame = self.cap.read()
            timestamp = time.time()
            if ret:
                # Mono camera: frame is already grayscale (or convert if needed)
                gray = self._ensure_grayscale(frame)
                # Fan out to all process workers
                for buf in self.process_buffers:
                    buf.try_write(timestamp, gray)
                # Record raw mono frame
                if self.recording:
                    self.record_buffer.try_write(timestamp, gray)
            ...
    def stop(self):
        self.running = False
```

##### ProcessWorker
```python
class ProcessWorker:
    """Reads from raw_buffer, runs process_frame logic, writes to result_buffer."""
    def __init__(self, raw_buffer: SharedFrameBuffer, result_buffer: SharedFrameBuffer,
                 threshold: int, minarea: int):
        # All processing parameters as typed attributes
        self.threshold: int = threshold
        self.minarea: int = minarea
        self.mask_enabled: bool = False
        self.mask_coords: Optional[list] = None
        self.mode: str = 'grayscale'
        ...
    def run(self):
        while self.running:
            item = self.raw_buffer.read_blocking(timeout=0.05)
            if item is None:
                continue
            timestamp, frame = item
            processed_frame, points, contour = self.process_frame(frame)
            self.result_buffer.try_write_result(timestamp, processed_frame, points, contour)
    
    def process_frame(self, frame: np.ndarray):
        """Same logic as current VideoThread.process_frame, moved here."""
        ...
    def apply_mask(self, frame): ...
    def apply_circular_mask(self, frame): ...
    def apply_rectangular_mask(self, frame): ...
```

**Cython readiness**: `process_frame` uses only NumPy/OpenCV operations. All attributes are simple types (`int`, `bool`, `np.ndarray`). Converting to `cdef class` with `cdef int threshold` etc. is straightforward. The `process_frame` inner loop over contours can use `nogil` sections with memoryviews.

##### RecordWorker
```python
class RecordWorker:
    """Reads from record_buffer, writes frames via FFMPEG subprocess (GPU-accelerated)."""
    def __init__(self, record_buffer: SharedFrameBuffer):
        self.running: bool = True
        self._ffmpeg_process: Optional[subprocess.Popen] = None
        ...
    def run(self):
        while self.running:
            item = self.record_buffer.read_blocking(timeout=0.05)
            if item is None:
                continue
            timestamp, frame = item
            if self._ffmpeg_process is not None:
                self._ffmpeg_process.stdin.write(frame.tobytes())
    def initialize_writer(self, filepath, fps, frame_size, 
                          encoder='h264_nvenc'):  # GPU-accelerated default
        """Start FFMPEG subprocess with GPU encoding.
        Falls back to libx264 if GPU encoder unavailable."""
        ...
    def release_writer(self): ...
    def stop(self): ...
```

> [!NOTE]
> The `RecordWorker` launches an `ffmpeg` subprocess and pipes raw frame bytes to its stdin. This is significantly faster than `cv2.VideoWriter` for GPU-accelerated encoding and avoids the fourCC codec limitations. The `encoder` parameter allows selecting between `h264_nvenc` (NVIDIA), `h264_vaapi` (Intel/AMD), or `libx264` (CPU fallback).

---

### VideoThread refactor

#### [MODIFY] [videomodule.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videomodule.py)

The existing `VideoThread` class is refactored from a monolithic worker to a **coordinator** that:
1. Creates the `SharedFrameBuffer` instances and worker objects.
2. Starts/stops the worker threads.
3. In its `run()` loop, drains the result buffer and emits `frame_processed` signals (Qt signal emission must happen from a QThread).
4. Delegates parameter updates (threshold, mask, etc.) to the `ProcessWorker`.

**Public API preserved** — all existing methods and signals remain, just their internals change:

| Method | Change |
|---|---|
| `__init__` | Creates buffers + workers instead of doing everything inline. Accepts optional `extra_workers` list for fan-out. |
| `run()` | Starts all worker threads (capture + N process + record), then loops draining result buffers → emit signals |
| `set_threshold()` | Forwards to `self.process_workers[0].threshold = value` (primary worker) |
| `set_minarea()` | Forwards to `self.process_workers[0].minarea = value` |
| `set_circular_mask()` | Forwards to `self.process_workers[0].set_circular_mask(coords)` |
| `set_rectangular_mask()` | Forwards to `self.process_workers[0].set_rectangular_mask(coords)` |
| `disable_mask()` | Forwards to `self.process_workers[0].disable_mask()` |
| `get_mask()` | Reads from `self.process_workers[0]` |
| `set_mode()` | Forwards to `self.process_workers[0].mode = mode` |
| `add_process_worker()` | **NEW** — Registers an additional ProcessWorker subclass for parallel analysis |
| `start_recording()` | Signals `CaptureWorker` to begin writing to `record_buffer` + initializes `RecordWorker` (FFMPEG) |
| `stop_recording()` | Signals `CaptureWorker` to stop writing + `RecordWorker` to flush |
| `process_frame()` | Moved to `ProcessWorker.process_frame()` |
| `apply_mask()` / `apply_circular_mask()` / `apply_rectangular_mask()` | Moved to `ProcessWorker` |
| `store_tracking_data()` | Stays in `VideoThread` (called from the drain loop) |
| `append_to_file()` | Unchanged |
| `stop()` | Stops all workers, then self |

##### Sketch of the new `run()`:

```python
def run(self):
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
    self._capture_thread.join(timeout=2.0)
    for t in self._process_threads:
        t.join(timeout=2.0)
    self._record_thread.join(timeout=2.0)
    
    if self.cap:
        self.cap.release()
    print("Video thread stopped and resources released.")
```

---

### Downstream — no changes required

#### [NO CHANGE] [video_widget.py](file:///home/jaralab/src/phonotaxis/phonotaxis/widgets/video_widget.py)
The widget connects to `VideoThread.frame_processed` — signal signature is unchanged.

#### [NO CHANGE] [videomodule.py — VideoInterface class](file:///home/jaralab/src/phonotaxis/phonotaxis/videomodule.py#L520-L810)
`VideoInterface` connects to `frame_processed` and calls methods like `set_threshold()` — all preserved.

#### [NO CHANGE] [VideoThreadBlackDetect](file:///home/jaralab/src/phonotaxis/phonotaxis/videomodule.py#L814-L830)
Subclass overrides `process_frame()`. Since `ProcessWorker.process_frame` is called by the worker, this subclass will need a minor adaptation (its own `ProcessWorker` subclass or a callback). I'll handle this as a compatibility shim.

#### [NO CHANGE] Example scripts
[example_video_tracking.py](file:///home/jaralab/src/phonotaxis/examples/example_video_tracking.py), [example_sound_on_roi.py](file:///home/jaralab/src/phonotaxis/examples/example_sound_on_roi.py), [example_initzone_and_ports.py](file:///home/jaralab/src/phonotaxis/examples/example_initzone_and_ports.py) — all use the public API which is unchanged.

---

### Tests

#### [NEW] [test_videothread.py](file:///home/jaralab/src/phonotaxis/tests/test_videothread.py)

New test file covering:
- `SharedFrameBuffer`: write/read correctness, overflow behavior, empty-read behavior
- `ProcessWorker.process_frame`: same-output regression against current `VideoThread.process_frame` with known test frames
- `VideoThread` integration: start, emit signals, stop lifecycle (using a mock camera or test video file)

---

## File Summary

| File | Action | Description |
|---|---|---|
| `phonotaxis/sharedbuffer.py` | **NEW** | SPSC ring buffer for inter-thread frame passing |
| `phonotaxis/videoworkers.py` | **NEW** | CaptureWorker, ProcessWorker, RecordWorker classes |
| `phonotaxis/videomodule.py` | **MODIFY** | Refactor VideoThread to coordinator; move processing logic to workers |
| `tests/test_videothread.py` | **NEW** | Unit tests for buffers, workers, and integration |

## Verification Plan

### Automated Tests
```bash
pytest tests/test_videothread.py -v          # New tests for buffer + workers
pytest tests/ -v                              # Full suite to catch regressions
```

### Manual Verification
- Run `python examples/example_video_tracking.py` with a camera (or emulated video source) and verify:
  - Video displays without visible lag or artifacts
  - Tracking overlay (centroid, contour, trail) works as before
  - Threshold/minarea sliders update in real time
  - Recording produces a valid video file
- Run `python examples/example_initzone_and_ports.py` and verify zone entry/exit events fire correctly through `VideoInterface`
