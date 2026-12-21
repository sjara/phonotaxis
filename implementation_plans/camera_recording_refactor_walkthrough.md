# Walkthrough: Camera Recording & Pipeline Refactoring

This document describes the architectural changes implemented to unify the non-blocking video pipeline, isolate camera hardware logic, resolve GIL contention, and make the synchronization model fully reactive.

## Summary of Changes

### 1. Camera Abstraction Layer & On-Demand Compatibility
- Created [videosource.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videosource.py):
  - Exposes the abstract base class `VideoSource`.
  - Implements the OpenCV concrete subclass `CV2VideoSource`.
  - Concrete properties like `fps`, `frame_width`, and `frame_height` automatically open the source on-demand if accessed before explicit initialization.
  - The capture thread (`CaptureWorker` & `FileCaptureWorker`) receives this abstraction, enabling seamless integration with non-cv2 devices (e.g. GigE/Usb3 vision cameras via PySpin or Aravis) without modifications to the pipeline workers.

### 2. Lock-Protected pre-allocated Circular Ring Buffer
- Implemented `ResultRingBuffer` in [resultbus.py](file:///home/jaralab/src/phonotaxis/phonotaxis/resultbus.py):
  - Uses a pre-allocated python list (`[None] * capacity`) with circular write/read indices to completely bypass runtime memory allocations.
  - Implements thread-safe, drop-oldest overwrite behavior under a mutex lock to avoid GIL stalls.
- Updated `ResultBus` to use `ResultRingBuffer` for fanning out data to subscribers.
- Modified `ResultBuffer` in [sharedbuffer.py](file:///home/jaralab/src/phonotaxis/phonotaxis/sharedbuffer.py) to adopt the same circular indexing mechanism.

### 3. Reactive Thread-Blocking Synchronization
- Integrated a reactive blocking mechanism using a shared `threading.Event`:
  - Updated `ResultBuffer` to accept a shared `threading.Event` which is set whenever a new result is written.
  - Linked this shared event to all process worker result buffers in `VideoThread` (including those added dynamically via `add_process_worker`).
  - Replaced the coordinator's polling loop (`try_read_result()` + `QThread.msleep(1)`) in `VideoThread.run()` with a reactive block on `self._result_ready_event.wait(timeout=0.05)`.
  - Wakes up the coordinator thread immediately when new results arrive, keeping idle CPU usage at exactly 0% and eliminating polling-induced latency.

### 4. Pipeline Workers & Lifecycle
- Updated all workers in [videoworkers.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videoworkers.py):
  - `CaptureWorker` and `FileCaptureWorker`: Consume from the unified `VideoSource` abstraction and publish directly to `ResultBus` topics.
  - `ProcessWorker`: Subscribes to the `ResultBus` and publishes process results dynamically. Exposes the `raw_buffer` property for backward compatibility with diagnostic scripts.
  - `ContourTracker`: Accepts a single `WorkerResult` and returns standardized dicts containing the `'frame'` key.
  - `RecordWorker`: Subscribes to the `ResultBus`, dynamically instantiates FFMPEG on the first received frame (to avoid blocking at startup), and cleans up processes safely on stop.
- Modified `VideoThread` in [videomodule.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videomodule.py):
  - Accepts a `camera_index` which can be an integer, file path, or a pre-configured `VideoSource` instance.
  - Opens the source asynchronously inside the capture worker's thread, preventing UI/GUI thread blocking.
  - Added a compatibility property `.cap` that resolves the underlying `cv2.VideoCapture` object on demand (e.g., for scaling init-zones/masks inside external paradigms like `locomotion_action_space.py`).
  - Correctly configured the primary worker to publish to `result_bus` (via `publish_to_bus`) to route tracking frames downstream to subscribers.
  - Removed the `SharedFrameBuffer` dependency from the main pipeline and mapped all frame flows through the `ResultBus`.

---

## Verification & Testing

### Automated Test Suite
All 218 test cases run and pass cleanly:
```bash
$ pytest tests/ -v
============================= 218 passed in 3.93s ==============================
```

### High-Throughput Performance Benchmarks
We verified pipeline throughput and latency by running the benchmark with tracking and recording enabled:
```bash
$ python tests/benchmark_videothread.py --duration 3 --fps 210 --record --encoder libx264
```
**Results Summary**:
- **Target FPS**: 210.0
- **Actual Captured FPS**: 200.21 FPS
- **Actual Processed FPS**: 199.87 FPS
- **Pipeline Dropped Frames**: 1 frame (0.17%)
- **Latency (Capture to Display)**:
  - **Mean**: 2.13 ms
  - **95th Percentile**: 2.88 ms
  - **99th Percentile**: 3.71 ms
- **Success Criteria**: Mean latency (2.13 ms) is well below the single frame interval of 4.76 ms.

### Paradigm Integration Benchmark (Reactive Optimization)
We executed the benchmark with the full headless `locomotion_action_space` paradigm to compare the reactive mechanism against the previous polling model:
```bash
$ python tests/benchmark_videothread.py --video ../a25/05292026_2208_a25.avi --paradigm locomotion_action_space --fps 210 --record --encoder h264_nvenc
```
**Results Comparison**:
- **Paradigm**: `locomotion_action_space`
- **Frames Processed**: 1082 (195.15 FPS)
- **Pipeline Dropped Frames**: 1 frame (0.09%)
- **Locomotion Worker Dropped Frames**: 0 frames (0.00%)
- **Latency**:
  - **Mean**: **2.59 ms** (dropped from **3.17 ms**, an 18.3% improvement)
  - **95th Percentile**: **3.13 ms** (dropped from **3.92 ms**, a 20.1% improvement)
  - **99th Percentile**: **3.63 ms** (dropped from **4.37 ms**, a 16.9% improvement)
