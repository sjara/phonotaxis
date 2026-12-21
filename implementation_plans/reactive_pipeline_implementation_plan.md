# Implementation Plan: Reactive Pipeline Synchronization

This plan proposes transitioning the video pipeline from a polling model (which uses `time.sleep` and `QThread.msleep`) to a reactive, event-driven model using `threading.Event` synchronization.

## User Review Required

> [!IMPORTANT]
> **Why Asyncio (Strategy 3) is a Bottleneck for CPU-Bound Pipelines**
> Python's `asyncio` is single-threaded and cooperative. Our workers perform CPU-bound tasks (e.g. OpenCV contour tracking, Gaussian blur, frame thresholding, and ffmpeg raw-video serialization).
> If these tasks are run on a single `asyncio` event loop, they will block the entire loop, starving frame capture and recording and causing massive frame drops. 
> To run them concurrently without blocking the async loop, we would need to run each worker in a `ThreadPoolExecutor` or `ProcessPoolExecutor`. This re-introduces OS threads/processes but wraps them in async futures, adding GIL overhead and complexity.

> [!TIP]
> **Proposed Alternative: Reactive OS Threads**
> We can keep the existing, highly optimized multithreaded architecture (where workers execute concurrently on separate OS threads) but make the coordinator (`VideoThread`) reactive:
> 1. Add a shared `threading.Event` that all process workers set upon publishing a new result.
> 2. Replace the polling loop (`try_read_result()` + `msleep(1)`) in `VideoThread` with a blocking `event.wait(timeout=0.05)`.
> 3. This ensures that the coordinator thread sleeps at 0% CPU usage and wakes up instantly the moment any process worker produces a result, achieving a purely reactive pipeline with zero polling delays.

---

## Proposed Changes

### Component 1: ResultBuffer

#### [MODIFY] [sharedbuffer.py](file:///home/jaralab/src/phonotaxis/phonotaxis/sharedbuffer.py)
- Update `ResultBuffer` to accept a shared `threading.Event` or signal event.
- In `try_write_result()`, set the event after writing.

### Component 2: VideoThread Coordinator

#### [MODIFY] [videomodule.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videomodule.py)
- Create a shared `threading.Event` in `VideoThread.__init__`.
- Register this shared event with all registered `ProcessWorker` result buffers.
- In `VideoThread.run()`, replace the `QThread.msleep(1)` polling loop with:
  ```python
  if not got_result:
      self._result_ready_event.wait(timeout=0.05)
      self._result_ready_event.clear()
  ```

---

## Verification Plan

### Automated Tests
- Run unit tests:
  ```bash
  pytest tests/
  ```

### Manual Verification
- Run the video thread benchmark with the locomotion paradigm to verify FPS, latency, and CPU usage:
  ```bash
  python tests/benchmark_videothread.py --video ../a25/05292026_2208_a25.avi --paradigm locomotion_action_space --fps 210 --record --encoder h264_nvenc
  ```
