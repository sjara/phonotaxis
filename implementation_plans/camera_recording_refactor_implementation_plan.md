# [UPDATED] Refactor Camera & Recording to ResultBus / ResultBuffer

Refactor camera capture, recording, and processing workers to run entirely on the thread-safe `ResultBus` and `ResultBuffer` pattern. We will deprecate/eliminate the use of `SharedFrameBuffer` in the default pipeline. `CaptureWorker` and `FileCaptureWorker` will publish captured frames directly to a bus topic, and `RecordWorker` will subscribe to bus topics, enabling recording of raw, processed, or multiple video streams dynamically.

## Proposed Changes

### 1. [MODIFY] [videoworkers.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videoworkers.py)

#### CaptureWorker
- Change the constructor to accept `camera_index` (int) and `publish_to_bus: ResultBus`.
- Keep deprecated arguments (`cap`, `process_buffers`, `record_worker`) for full backward compatibility with older tests and custom pipelines.
- Add `self.ready_event = threading.Event()` and `self.error_message = None`.
- In `run()`:
  - Initialize the camera `cv2.VideoCapture` if `self.cap` is None.
  - Check for opening failure, populate `self.error_message`, set `ready_event`, and return.
  - Otherwise, read and cache properties (`self.fps`, `self.frame_width`, `self.frame_height`), then set `ready_event`.
  - In the capture loop, wrap the grayscale frame in `WorkerResult(timestamp, {'frame': gray}, self.name)` and publish to `publish_to_bus`.
  - Write to legacy `process_buffers` and `record_worker` if those were supplied in the constructor (backward compatibility).
- In `stop()`, set `self.running = False` and call `self.cap.release()`.

#### FileCaptureWorker
- Apply the identical signature change: accept `camera_index` (str), `publish_to_bus`, and legacy arguments.
- Open camera inside `run()`, cache properties, set `ready_event`, and release cap on `stop()`.
- Implement dynamic `wait_on_full` flow by inspecting if any subscriber queue for this publisher topic is full:
  ```python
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
  ```

#### RecordWorker
- Constructor signature: `def __init__(self, bus: Optional[ResultBus] = None, subscribe_to: Optional[str] = None, name: str = 'recorder', record_buffer=None)`
- If `bus` and `subscribe_to` are provided, subscribe to the bus topic and store the subscription queue.
- Maintain a flag `self.recording = False`.
- In `start_recording(self, filepath, fps, encoder='h264_nvenc')`, store these parameters and set `self.recording = True`.
- In `stop_recording(self)`, set `self.recording = False` and call `self.release_writer()`.
- In `write_frame(self, timestamp, frame)`:
  - If `self._ffmpeg_process` is None, dynamically initialize the ffmpeg writer using the frame shape: `height, width = frame.shape[:2]` and the stored `fps` / `encoder` properties.
  - Write frame to stdin.
- In `run()`:
  - If `self._subscription_queue` is active, loop and read from the subscription queue. If `self.recording` is True, write the frame.
  - If not active, run an idle sleep loop to allow legacy callers to write frames directly.
- In `stop()`, set `self.running = False` and stop/release the recording writer.

#### ContourTracker
- Adapt `__call__` to accept either `(timestamp, frame)` or `(msg: WorkerResult)` (bus mode). In the latter case, extract timestamp and frame from the message.
- Rename `'processed_frame'` key in return dictionary to `'frame'`.

#### ProcessWorker
- In `run()`, change the key filter `if k not in ('processed_frame', 'contour')` to `if k not in ('frame', 'contour')`.

---

### 2. [MODIFY] [videomodule.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videomodule.py)

#### VideoThread
- In `__init__`:
  - Do not call `initialize_camera()`.
  - Initialize `self.result_bus = ResultBus()` and `self.result_buffer = ResultBuffer()`.
  - Instantiate `self.capture_worker` as either `FileCaptureWorker` or `CaptureWorker`, passing `self.camera_index` and `self.result_bus`.
  - Instantiate the primary tracking `ProcessWorker` subscribing to the topic `'capture'`.
  - Instantiate the default `RecordWorker` subscribing to the topic `'capture'` and store it in `self.record_workers = {'record_worker': ...}`.
- In `run()`:
  - Spawn the capture thread first and wait on `self.capture_worker.ready_event`.
  - Check `self.capture_worker.error_message`. If present, emit `camera_error_signal` and return.
  - Resolve `self.fps` from the capture worker (fallback to `RECORDING_FPS` if <= 0).
  - Spawn all process and record worker threads.
  - In the coordinator draining loop: check for `'frame'` instead of `'processed_frame'`.
  - When checking if FileCaptureWorker has completed: look at the queues and processing status of workers, omitting the check on `raw_buffer`.
  - At shutdown: call `stop()` on all record workers and capture workers.
- Expose `add_record_worker(name, subscribe_to)`:
  - Instantiates a new `RecordWorker` subscribing to the specified bus topic, registers it, and starts its thread if the coordinator is already running.
- In `start_recording(filepath, name='record_worker')`:
  - Fetch record worker by name, call `start_recording(filepath, self.fps)`.
- In `stop_recording(name='record_worker')`:
  - Fetch record worker by name, call `stop_recording()`.

---

## Verification Plan

### Automated Tests
Run the test suite using the virtual environment's pytest executable:
```bash
/home/jaralab/.virtualenvs/phonotaxis/bin/pytest tests/test_videothread.py -v
```

### Manual Verification
1. **Pipeline Benchmark**: Run the benchmark script with recording enabled:
   ```bash
   /home/jaralab/.virtualenvs/phonotaxis/bin/python tests/benchmark_videothread.py --duration 3 --fps 60 --record --encoder libx264
   ```
   Verify that:
   - Output file is correctly written and non-empty.
   - Captured and processed frame counts match.
   - Latency remains low.

2. **Multiple Video Streams**:
   - Add a test or demo to add a second record worker subscribing to `'contour_tracker'` (processed/binary frames) and verify that both the raw video and processed video are recorded simultaneously.
