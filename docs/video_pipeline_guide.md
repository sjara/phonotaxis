# Video Processing Pipeline — Architecture & Developer Guide

This document describes the multi-threaded video processing pipeline introduced in the
`video_multithreading` refactor and explains how to use or extend it when building new
paradigms.

---

## Table of Contents

1. [Overview](#overview)
2. [Architecture](#architecture)
   - [Thread Topology](#thread-topology)
   - [Data-Flow Diagram](#data-flow-diagram)
   - [Key Classes](#key-classes)
3. [Thread-Safety Primitives](#thread-safety-primitives)
   - [ResultBus (pub/sub)](#resultbus-pubsub)
   - [ResultRingBuffer](#resultringbuffer)
   - [SharedBuffer (point-to-point)](#sharedbuffer-point-to-point)
4. [Built-In Workers](#built-in-workers)
   - [CaptureWorker / FileCaptureWorker](#captureworker--filecaptureworker)
   - [ContourTracker](#contourtracker)
   - [ProcessWorker](#processworker)
   - [RecordWorker](#recordworker)
5. [VideoThread — The Coordinator](#videothread--the-coordinator)
6. [Using the Pipeline in a Paradigm](#using-the-pipeline-in-a-paradigm)
   - [Default usage (no custom workers)](#default-usage-no-custom-workers)
   - [Adding a custom downstream worker](#adding-a-custom-downstream-worker)
   - [Chaining workers (fan-out)](#chaining-workers-fan-out)
7. [Writing a Strategy](#writing-a-strategy)
   - [Strategy interface](#strategy-interface)
   - [Minimal example](#minimal-example)
   - [Stateful strategy example](#stateful-strategy-example)
8. [Registering a Worker at Runtime](#registering-a-worker-at-runtime)
9. [VideoSource — Swapping the Camera Backend](#videosource--swapping-the-camera-backend)
10. [Main Chain, Connections and Frame Log](#main-chain-connections-and-frame-log)
11. [Frame IDs, Capture Time and Drops](#frame-ids-capture-time-and-drops)
12. [Performance Notes & Tuning](#performance-notes--tuning)
13. [Benchmark Tool](#benchmark-tool)
14. [Latency Budget](#latency-budget)
15. [Module Reference](#module-reference)

---

## Overview

Before this refactor, the `VideoThread` class ran the entire video lifecycle — frame capture,
image masking, contour detection, HDF5 bookkeeping, disk recording, and Qt signal emission —
sequentially in a single loop. Any slowdown in one stage backpressured the entire pipeline and
caused dropped frames.

The refactored pipeline decomposes each responsibility into an isolated class that runs in its
own `threading.Thread`. Stages communicate asynchronously via a thread-safe publish/subscribe
bus (`ResultBus`). The `VideoThread` becomes a thin Qt coordinator: it starts/stops worker
threads and drains result buffers to emit signals on the Qt thread, where they are safe to
connect to GUI widgets.

**Benchmarked results** (`devel/benchmark_videothread.py`, 210 FPS target, 5 s, no recording,
latency = capture timestamp → `frame_processed` slot; measured 2026-12-03 on the rig PC):

| Configuration | FPS processed | Drop Rate | Mean Latency | p95 | p99 |
|---|---|---|---|---|---|
| Default pipeline, synthetic 1440×1080 | 209.2 | 0.10% | 1.58 ms | 1.99 ms | 2.57 ms |
| Locomotion paradigm, synthetic 1440×1080 | 206.1 | 0.29% | 2.88 ms | 3.38 ms | 6.87 ms |
| Locomotion paradigm, real 210 FPS rodent video | 208.6 | 0.19% | 3.03 ms | 4.69 ms | 7.67 ms |

Mean latency is within the 4.76 ms frame interval at 210 FPS. Recording adds encoder load:
these runs exclude it because the NVIDIA driver was not loaded at the time of measurement
(with software `libx264` at 1440×1080 the locomotion run measured 6.6 ms mean).

---

## Architecture

### Thread Topology

```
Thread 1 (capture)       Thread 2 (contour tracker)      Thread 3 (your worker)
┌─────────────────┐      ┌──────────────────────────┐    ┌──────────────────────┐
│  CaptureWorker  │──►──►│  ProcessWorker            │    │  ProcessWorker       │
│  (VideoSource)  │      │  strategy: ContourTracker │    │  strategy: your fn   │
└─────────────────┘      └──────────────────────────┘    └──────────────────────┘
        │                         │                                │
        │   ResultBus             │  SharedBuffer                  │  SharedBuffer
        │   topic: 'capture'      │  (+ threading.Event)           │  (+ threading.Event)
        ▼                         ▼                                ▼
  ┌──────────┐          ┌──────────────────────────────────────────────────────────┐
  │ResultBus │          │         VideoThread (QThread coordinator)                │
  └──────────┘          │  drain loop → frame_processed.emit(ts, frame, pts, cnt) │
        │               └──────────────────────────────────────────────────────────┘
        │
        ▼  Thread N (recorder)
  ┌─────────────┐
  │ RecordWorker│──► ffmpeg subprocess (h264_nvenc / libx264)
  └─────────────┘
```

### Data-Flow Diagram

```mermaid
graph TD
    Src[VideoSource<br/>CV2VideoSource / File / GigE] -->|Raw Grayscale Frames| Cap

    subgraph CaptureThread ["Capture Thread (Elevated Priority)"]
        Cap(CaptureWorker / FileCaptureWorker)
    end

    Cap -->|Publish topic: 'capture'| Bus[ResultBus]

    subgraph ProcessingThreads ["Parallel Processing Threads"]
        PW1[ProcessWorker: ContourTracker]
        PW2[ProcessWorker: Your Strategy<br/>latest_only=True]
    end

    subgraph RecordThread ["Video Recording Thread"]
        RW[RecordWorker]
    end

    Bus -->|ResultRingBuffer| PW1
    Bus -->|ResultRingBuffer| PW2
    Bus -->|ResultRingBuffer| RW

    subgraph CoordinatorThread ["Qt Coordinator Thread (VideoThread)"]
        VT[VideoThread]
    end

    PW1 -->|SharedBuffer + Event| VT
    VT -->|frame_processed signal| UI[VideoWidget / GUI]
    RW -->|Pipe raw bytes| FF[FFmpeg Subprocess<br/>h264_nvenc / libx264]
```

### Key Classes

| Class | Module | Responsibility |
|---|---|---|
| `VideoSource` / `CV2VideoSource` | `videosource` | Abstract camera interface; OpenCV implementation |
| `WorkerResult` | `resultbus` | Generic result container (`timestamp`, `data` dict, `worker_name`) |
| `ResultBus` | `resultbus` | Thread-safe pub/sub fan-out channel |
| `ResultRingBuffer` | `resultbus` | Pre-allocated circular subscriber queue |
| `SharedBuffer` | `resultbus` | Point-to-point result buffer (worker → coordinator) |
| `CaptureWorker` | `videoworkers` | Live camera capture; publishes to `ResultBus` |
| `FileCaptureWorker` | `videoworkers` | File playback capture with rate-limiting and back-pressure |
| `ContourTracker` | `videoworkers` | Default strategy: mask → threshold → contour → centroid |
| `ProcessWorker` | `videoworkers` | Generic pipeline stage; runs any injected strategy callable |
| `RecordWorker` | `videoworkers` | Writes frames to disk via FFmpeg subprocess |
| `VideoThread` | `videomodule` | Qt coordinator: starts workers, drains results, emits signals |
| `VideoInterface` | `videomodule` | Translates centroid positions into state-machine zone events |

---

## Thread-Safety Primitives

### ResultBus (pub/sub)

`ResultBus` is the central message router. Any number of workers can subscribe to any named
topic; any publisher can push to any topic.

```python
from phonotaxis.resultbus import ResultBus, WorkerResult

bus = ResultBus()

# Subscribe: returns a ResultRingBuffer
my_queue = bus.subscribe('capture', maxsize=8)

# Publish: routes to all subscribers of result.worker_name
result = WorkerResult(timestamp=time.time(), data={'frame': frame}, worker_name='capture')
bus.publish(result)

# Consume in subscriber thread
msg = my_queue.get(timeout=0.05)    # blocks; raises queue.Empty on timeout
msg = my_queue.get_nowait()         # non-blocking; raises queue.Empty if empty
```

**Drop-oldest policy**: when a subscriber's `ResultRingBuffer` is full, the oldest unread item
is silently overwritten. This prevents a slow subscriber from blocking the publisher or
accumulating unbounded memory.

### ResultRingBuffer

A pre-allocated circular buffer used internally by `ResultBus`. Direct use is rare, but it
exposes the same queue-like interface:

```python
buf.put_nowait(item)         # write (overwrites oldest if full)
buf.get(timeout=0.05)        # blocking read
buf.get_nowait()             # non-blocking read
buf.empty() / buf.full()     # state queries
```

### SharedBuffer (point-to-point)

Each `ProcessWorker` writes its finished `WorkerResult` into a dedicated `SharedBuffer` so
the `VideoThread` coordinator can poll it without holding any lock across signal emission.

The coordinator injects a shared `threading.Event` into every `SharedBuffer`. When any worker
writes a result, it sets the event, waking the coordinator immediately rather than waiting for
a 50 ms timeout.

```python
from phonotaxis.resultbus import SharedBuffer
import threading

event = threading.Event()
buf = SharedBuffer(capacity=1, event=event)

# Worker thread
buf.try_write_result(result)      # non-blocking; overwrites previous if unread

# Coordinator thread
result = buf.try_read_result()    # returns WorkerResult or None
```

---

## Built-In Workers

### CaptureWorker / FileCaptureWorker

Both workers open a `VideoSource`, read grayscale frames, and publish them to the `ResultBus`
under the topic name `'capture'` (configurable via the `name` parameter).

`FileCaptureWorker` adds:
- **`fps_limit`** — cap playback speed (useful for replay at target FPS).
- **`loop`** — repeat the file automatically.
- **`paused`** — start in a paused state; toggle at runtime via `worker.paused = True/False`.
- **`wait_on_full`** — when `True`, blocks before publishing if any subscriber queue is full.
  Use this for offline analysis where you want zero dropped frames rather than real-time
  throughput.

Both workers set a `ready_event` (`threading.Event`) once the source is successfully opened.
`VideoThread.run()` blocks on this event (5 s timeout) before starting downstream workers.

Every frame they publish carries a `frame_id` and clock metadata; see
[Frame IDs, Capture Time and Drops](#frame-ids-capture-time-and-drops).

### ContourTracker

`ContourTracker` is a callable strategy (implements `__call__`) that performs the standard
dark-object tracking pipeline:

1. Apply optional circular or rectangular mask (cached after first computation).
2. Invert the grayscale frame.
3. Apply Gaussian blur to reduce noise.
4. Threshold to produce a binary frame.
5. Apply morphological closing to fill holes in blobs.
6. Find external contours; select the largest one above `minarea`.
7. Compute centroid and orientation via image moments.

**Returns** a `dict` with:
```python
{
    'frame':        np.ndarray,    # display frame (grayscale or binary per mode)
    'points':       ((cX, cY),),   # tuple of tracked centroids
    'contour':      np.ndarray,    # largest contour, or None
    'orientations': (angle,),      # orientation in radians, or (0.0,)
}
```

The `orientations` key is always present, allowing downstream workers (e.g. kinematics) to
consume heading angle without any inter-worker monkey-patching.

**Mask methods** (thread-safe to call from the Qt thread while the worker is running):
```python
tracker.set_circular_mask([cx, cy, radius])
tracker.set_rectangular_mask([x1, y1, x2, y2])
tracker.disable_mask()
```

### ProcessWorker

`ProcessWorker` is the generic pipeline stage. It is not specific to contour tracking — it
runs any callable strategy against a stream of `WorkerResult` messages from the bus.

**Constructor parameters:**
```python
ProcessWorker(
    strategy,          # callable: (WorkerResult) -> dict | None
    result_buffer,     # SharedBuffer — where to put finished results
    name='worker',     # identifies this worker in logs and on the bus
    bus=...,           # ResultBus to subscribe to
    subscribe_to='capture',  # topic name to subscribe to
    publish_to_bus=None,     # optionally re-publish results to a second ResultBus
    on_start=None,           # callable — run once inside the worker thread before loop
    on_stop=None,            # callable — run once inside the worker thread after loop
    latest_only=False,       # if True, drain stale messages before processing
)
```

**`latest_only` mode** is critical for slow analysis strategies (e.g. kinematics, ML
inference). Without it, a strategy that takes 10 ms per frame at 200 FPS will accumulate an
unbounded backlog. With `latest_only=True`, the worker drains any queued messages and
processes only the most recently arrived one:

```python
# With latest_only=True, the worker always works on the freshest frame
loco_worker = ProcessWorker(
    strategy=loco_strategy,
    result_buffer=loco_buffer,
    name='locomotion',
    bus=video_thread.result_bus,
    subscribe_to='contour_tracker',   # subscribe to contour results, not raw capture
    latest_only=True,
)
```

### RecordWorker

`RecordWorker` subscribes to the `'capture'` bus topic and writes frames to disk when
recording is active. It launches an `ffmpeg` subprocess on the first frame of each recording
session (lazy initialization avoids blocking at startup).

**GPU-accelerated by default**: `h264_nvenc` is requested by default. `start_recording`
probes the requested encoder once per process (`videoworkers.encoder_available`, ~30 ms test
encode) and falls back to `libx264` if it cannot be opened — this catches both encoders missing
from the ffmpeg build and NVENC without a working NVIDIA driver.

Recording control is independent of the worker's `run()` loop. Each `start_recording` call
defines a session starting at that instant; `stop_recording` ends it. Frames are assigned to a
session by their *capture* timestamp, so frames still queued from before `start_recording` are
excluded and frames captured before `stop_recording` are still written. ffmpeg is opened and
closed only on the record thread; a file is finalised shortly (`stop_grace`, 0.1 s) after
`stop_recording`, and a new `start_recording` always starts a new file:
```python
record_worker.start_recording('/path/to/video.mp4', fps=60, encoder='h264_nvenc')
# ... experiment runs ...
record_worker.stop_recording()
```

---

## VideoThread — The Coordinator

`VideoThread` is still a `QThread` subclass. It owns:
- the capture worker;
- the **main chain**, with the tracker inline (see
  [Main Chain, Connections and Frame Log](#main-chain-connections-and-frame-log));
- the recorder;
- the **frame log**;
- any additional `ProcessWorker`s.

Its `run()`:

1. Starts the capture worker thread and blocks on `ready_event`.
2. Starts the frame log, the main chain (its own thread), the additional process workers and
   the record worker.
3. **Display loop.** At `display_fps` (default 60 Hz) it emits the newest main-chain frame on
   `frame_processed`, and the newest displayable result of each additional worker. Frames in
   between are not emitted, so the Qt queue can never build up a backlog, and nothing in the
   pipeline waits for the GUI. Every frame is still processed and logged.
4. **Shutdown** stops capture first, then the chain and workers, then the recorder, then the
   frame log. Queued frames are therefore still written.

`frame_processed` runs at display rate, not camera rate. Do not detect events in its slot:
short events can fall between two display frames. Events are produced inside the pipeline
instead (branch 3: detectors and task logic).

The tracking data (`timestamps`, `points`, `frame_ids`, `t_capture_ns`) are read from the
frame log. `append_to_file` writes `/videoTracking` and the full log under
`/videoTracking/frameLog`.

**Public API** (unchanged, plus the last three rows):

| Method / Property | Description |
|---|---|
| `frame_processed` signal | `(float, np.ndarray, tuple, object)` — timestamp, frame, points, contour |
| `camera_error_signal` signal | `(str)` — emitted on camera open failure |
| `set_threshold(value)` | Tracking threshold (0–255) |
| `set_minarea(value)` | Minimum contour area to consider valid |
| `set_circular_mask(coords)` | `[cx, cy, r]` |
| `set_rectangular_mask(coords)` | `[x1, y1, x2, y2]` |
| `set_rectangular_mask_from_center(cx, cy, w, h)` | Convenience form |
| `disable_mask()` | Remove active mask |
| `get_mask()` | Returns current mask dict or `None` |
| `set_mode(mode)` | `'grayscale'` or `'binary'` |
| `start_recording(filepath, fps, encoder)` | Begin recording |
| `stop_recording()` | End the current file; it is finalised on the record thread |
| `add_process_worker(worker)` | Register a custom `ProcessWorker` (asynchronous, own thread) |
| `add_module(module)` | Add an inline module to the main chain, after the tracker |
| `chain`, `frame_log` | The `MainChain` and its `FrameLog` |
| `drop_counts()` | Frames lost or skipped at each step |
| `result_bus` | The shared `ResultBus` for wiring custom workers |
| `cap` property | Returns the underlying `cv2.VideoCapture` (compat shim) |
| `paused` property | Pause/resume file playback |
| `append_to_file(h5file)` | Save tracking data to HDF5 |
| `stop()` | Graceful shutdown |

---

## Using the Pipeline in a Paradigm

### Default usage (no custom workers)

This is identical to usage before the refactor:

```python
from phonotaxis.videomodule import VideoThread, VideoInterface

# Create and start the video thread
video_thread = VideoThread(camera_index=0, tracking=True)
video_thread.set_circular_mask([320, 240, 180])
video_thread.start()

# Wire zone events to the state machine
interface = VideoInterface(
    video_thread=video_thread,
    zones={'init_zone': ('circular', (320, 240, 40))},
    event_offset=0,
)
interface.connect_state_machine(state_machine)

# Connect frame signal to the display widget
video_thread.frame_processed.connect(video_widget.update_frame)
```

### Adding a custom downstream worker

The recommended pattern for paradigm-specific analysis:

1. **Write a strategy callable** (see [Writing a Strategy](#writing-a-strategy)).
2. **Create a `ProcessWorker`** configured with your strategy and the shared bus.
3. **Register it** with `video_thread.add_process_worker(worker)`.
4. **Read results** from the worker's `result_buffer` or subscribe to its bus topic in another
   thread.

```python
from phonotaxis.resultbus import SharedBuffer
from phonotaxis.videoworkers import ProcessWorker
import threading

# 1. Define your strategy
class MyAnalysis:
    def __call__(self, msg):
        frame = msg.data['frame']
        points = msg.data.get('points', ())
        # ... perform analysis ...
        return {'my_metric': compute(frame, points)}

# 2. Create a SharedBuffer and ProcessWorker
my_buffer = SharedBuffer(event=video_thread._result_ready_event)
my_worker = ProcessWorker(
    strategy=MyAnalysis(),
    result_buffer=my_buffer,
    name='my_analysis',
    bus=video_thread.result_bus,
    subscribe_to='contour_tracker',   # receive contour-tracking results
    latest_only=True,                 # skip stale frames if analysis is slow
)

# 3. Register with VideoThread (creates and starts the thread automatically
#    if VideoThread is already running)
video_thread.add_process_worker(my_worker)

# 4. Read results from your own thread or a Qt timer
result = my_buffer.try_read_result()
if result is not None:
    value = result.data['my_metric']
```

> [!NOTE]
> When you subscribe to `'contour_tracker'` (as above), your strategy receives
> `WorkerResult` objects whose `data` dict contains the fields produced by `ContourTracker`:
> `frame`, `points`, `contour`, and `orientations`. Subscribe to `'capture'` instead to
> receive raw grayscale frames before tracking.

### Chaining workers (fan-out)

You can chain workers so that the output of one becomes the input of the next:

```python
# Primary worker publishes to result_bus under its own name
primary_worker = ProcessWorker(
    strategy=ContourTracker(threshold=128, minarea=4000),
    result_buffer=SharedBuffer(event=ready_event),
    name='contour_tracker',
    bus=result_bus,
    subscribe_to='capture',
    publish_to_bus=result_bus,   # <-- re-publish results for downstream
)

# Secondary worker subscribes to the primary's topic
secondary_worker = ProcessWorker(
    strategy=my_downstream_strategy,
    result_buffer=SharedBuffer(event=ready_event),
    name='downstream',
    bus=result_bus,
    subscribe_to='contour_tracker',
    latest_only=True,
)
```

The `VideoThread` primary worker already does this: it publishes to `result_bus` under the
name `'contour_tracker'`, so any worker that calls
`bus.subscribe('contour_tracker')` automatically receives a copy of every tracking result.

---

## Writing a Strategy

### Strategy interface

A strategy is any Python callable with the signature:

```python
def strategy(msg: WorkerResult) -> dict | None:
    ...
```

- **Input**: a `WorkerResult` from the bus. Access `msg.timestamp`, `msg.data`, and
  `msg.worker_name`.
- **Output**: a `dict` that becomes `WorkerResult.data` in the result passed to the
  coordinator, **or** `None` to suppress output for that frame.

There are no base classes to inherit and no registration decorators — just implement
`__call__`.

### Minimal example

Because `ProcessWorker` calls `strategy(msg)` with a single `WorkerResult` argument, any
callable works — including a lambda.

```python
# Lambda form — ideal for quick, one-liner strategies
strategy = lambda msg: {'mean_brightness': float(msg.data['frame'].mean())}

# Equivalent function form
def brightness_strategy(msg):
    frame = msg.data['frame']
    return {'mean_brightness': float(frame.mean())}
```

Other fields available on `msg`:
- `msg.data` — `dict` from the upstream worker (`'frame'`, `'points'`, `'contour'`, `'orientations'` when subscribing to `'contour_tracker'`)
- `msg.timestamp` — capture timestamp (`float`)
- `msg.worker_name` — name of the worker that produced this result (`str`)

### Stateful strategy example

Use a class when your strategy needs persistent state between frames (e.g. a running
filter, a model loaded from disk, or inter-frame kinematics):

```python
import numpy as np
from phonotaxis.resultbus import WorkerResult

class VelocityEstimator:
    """Estimates instantaneous velocity from successive centroid positions."""

    def __init__(self, smoothing: float = 0.8):
        self.smoothing = smoothing
        self._prev_point = None
        self._prev_ts = None
        self._velocity = 0.0

    def __call__(self, msg: WorkerResult) -> dict:
        points = msg.data.get('points', ())
        ts = msg.timestamp

        if not points or points[0] == (-1, -1):
            return {'velocity': self._velocity}

        cx, cy = points[0]

        if self._prev_point is not None and self._prev_ts is not None:
            dt = ts - self._prev_ts
            if dt > 0:
                dx = cx - self._prev_point[0]
                dy = cy - self._prev_point[1]
                raw_vel = np.hypot(dx, dy) / dt
                self._velocity = (
                    self.smoothing * self._velocity
                    + (1 - self.smoothing) * raw_vel
                )

        self._prev_point = (cx, cy)
        self._prev_ts = ts
        return {'velocity': self._velocity}
```

Usage in a paradigm:

```python
estimator = VelocityEstimator(smoothing=0.8)
vel_buffer = SharedBuffer(event=video_thread._result_ready_event)
vel_worker = ProcessWorker(
    strategy=estimator,
    result_buffer=vel_buffer,
    name='velocity',
    bus=video_thread.result_bus,
    subscribe_to='contour_tracker',
    latest_only=True,
)
video_thread.add_process_worker(vel_worker)
```

---

## Registering a Worker at Runtime

`VideoThread.add_process_worker(worker)` handles two cases:

1. **Before `video_thread.start()`** — the worker is added to the internal list and its
   thread is started during `run()` alongside the other workers.
2. **After `video_thread.start()`** (i.e. while the pipeline is live) — the worker thread is
   spawned immediately. This lets paradigms register workers lazily (e.g. only after the user
   clicks "Start Session").

In both cases `add_process_worker` links the worker's `result_buffer` to the shared
`_result_ready_event` so the coordinator wakes up for its results automatically.

> [!IMPORTANT]
> Build and fully configure your `ProcessWorker` (including the `SharedBuffer` and any bus
> subscriptions) **before** calling `add_process_worker`. The bus subscription is created
> inside `ProcessWorker.__init__`, so it is ready the moment the thread starts.

---

## VideoSource — Swapping the Camera Backend

`VideoSource` is an abstract interface in `phonotaxis/videosource.py`. To support a non-OpenCV
camera (e.g. a GigE camera via PySpin or Aravis), implement a subclass and pass it directly
to `VideoThread`:

```python
from phonotaxis.videosource import VideoSource
import numpy as np

class MyGigECamera(VideoSource):
    def __init__(self, serial_number: str):
        self._cam = None
        self._serial = serial_number

    def open(self) -> bool:
        # Initialize PySpin / Aravis / etc.
        self._cam = open_camera(self._serial)
        return self._cam is not None

    def read(self):
        frame = self._cam.get_next_image()
        return True, np.array(frame)

    def release(self):
        if self._cam:
            self._cam.close()
            self._cam = None

    @property
    def fps(self) -> float:
        return self._cam.get_fps() if self._cam else 0.0

    @property
    def frame_width(self) -> int:
        return self._cam.width if self._cam else 0

    @property
    def frame_height(self) -> int:
        return self._cam.height if self._cam else 0

# Use in a paradigm
source = MyGigECamera(serial_number='12345678')
video_thread = VideoThread(camera_index=source, tracking=True)
```

The rest of the pipeline (`CaptureWorker`, `ContourTracker`, `RecordWorker`, etc.) requires
no modifications.

**Hardware timestamps (optional).** `read()` is the only required read method. A source
whose camera reports a hardware timestamp and/or frame counter also overrides
`read_frame()` and sets the class attributes:

```python
from phonotaxis.videosource import VideoSource, FrameInfo
from phonotaxis.timing import now_ns

class MyCamera(VideoSource):
    provides_hw_timestamps = True
    provides_frame_ids = True

    def read_frame(self) -> FrameInfo:
        img, hw_ns, cam_id = self._grab()          # camera-specific
        return FrameInfo(True, img, now_ns(), hw_timestamp_ns=hw_ns, camera_frame_id=cam_id)
```

`hw_timestamp_ns` must be in nanoseconds on the camera's clock. It is validated at run time
(see below), so a camera that reports zeros falls back to host time instead of failing.

---

## Main Chain, Connections and Frame Log

`phonotaxis/pipeline.py` implements the model from
`implementation_plans/perception_task_separation_recommendation.md`. The pipeline is built from
**modules**, which are only computations (`step(input) -> output`), joined by **connections**,
which decide the thread and the timing alignment.

| Connection | How | Thread | Alignment |
|---|---|---|---|
| Inline | `chain.add(module)` | Main chain | Same frame; adds its time to the chain |
| Fork-join | `chain.add_parallel([...])` | — | Reserved; raises `NotImplementedError` until a measurement needs it |
| Async, latest | `AsyncLatest(module, source_topic)` | Its own | Newest input only (skips counted); output read with `packet.read_latest(name)`, with its source frame and age logged |
| Async, lossless | `AsyncLossless(module, source_topic)` | Its own | Every input, in order, processed in batches (`step_batch`); lag and backlog reported; queue overflow is an error |

### Writing a module

```python
from phonotaxis.pipeline import Module

class Speed(Module):
    name = 'speed'
    def step(self, packet):                       # inline: input is the FramePacket
        x, y = packet.get('contour_tracker')['points'][0]
        ...
        return {'speed': v}
    def log_fields(self, out):                    # scalars saved in the frame log
        return {'v': out['speed']}

video_thread.add_module(Speed())                  # runs on every processed frame
```

`packet.frame` holds `frame_id`, `image`, `t_capture_ns`, `t_capture_source` and the other
clocks. `packet.get(name)` returns an earlier module's output.

### The main chain (`MainChain`)

- **Frames:** takes the newest captured frame and counts the skipped ones (`chain.skipped`).
  In replay mode it processes every frame in order.
- **Order and timing:** runs the inline modules in order and stamps each step's time.
- **Budget:** checks a time budget of 70% of the frame interval at p99. If it is exceeded, it
  warns and names the slow steps.
- **Errors:** an exception is recorded on that frame and the frame's remaining steps are
  skipped. The chain keeps running.
- **Parameter changes** (`chain.update(name, **params)`, used by `VideoThread.set_threshold`
  and the mask setters) are applied between frames, so a module never sees a half-applied
  change.
- **Output:** every `FramePacket` is published on `chain.output` (a `Topic`) for async
  consumers, and kept in `chain.last_packet` for the display.
- **Thread switching:** at start-up the chain sets the interpreter's switch interval to 0.5 ms
  (`sys.setswitchinterval`).

### Frame log (`FrameLog`)

The log has one row per processed frame:
- `frame_id` and the clocks;
- `dur_us.<module>`: the time of each step;
- `<module>.<field>`: the module's `log_fields`;
- `merge.<source>.frame_id` / `.age_us`: the alignment of each latest-value merge;
- `error` and `params_changed`.

Rows are queued, and a writer thread stores them in chunked NumPy columns (about 8 bytes per
column per frame). `frame_log.arrays()` returns the columns; `frame_log.save(h5group)` writes
them.

### Replay

`ReplaySource(video)` reads the recorder's sidecar, so every frame keeps its original
`frame_id` and `t_capture_ns` (`t_capture_source = SIDECAR`). `VideoThread(ReplaySource(video),
replay=True, tracking=True)` processes every frame in order, as fast as possible.
`devel/replay_session.py <video> [--log live.h5]` does this headless and writes the frame log.
With `--log`, it reproduces the latest-value pairings recorded in a previous log
(`merge_plan_from_log`), so two replays give identical results.

---

## Observations, Detectors, Task Logic and Events

The main chain of every `VideoThread` is:

```
tracker -> kinematics -> [detectors / control mappers added with add_module]
              │ Observation per frame
              └─> observations topic ──async lossless──> task logic (add_task)
events (detectors + tasks) -> EventSink -> VideoThread.event_emitted (queued to the GUI thread)
                                         -> EventRouter / VideoInterface -> state machine
```

There are three layers, each with a data contract:
- **Perception** (framework, task-agnostic) produces an `Observation`.
- **Task logic** (paradigm) produces a `TaskOutput`.
- **Outputs**: events and control values.

### `Observation` and `Kinematics`

`Kinematics` (`phonotaxis/kinematics.py`) turns the tracker output into one `Observation` per
frame:
- `frame_id`, `t_capture_ns`, `t_capture_source`;
- `x`, `y`, `orientation`, `area`;
- `velocity` (px/s), `heading`, `angular_velocity` (rad/s);
- `dt` (s since the previous tracked sample);
- `valid` (false when nothing was tracked).

It replaces the copies of the kinematics in the `ptparadigms` processors.

- **Time base** (`dt_mode`):
  - `'timestamp'` (default) uses the frames' capture times, i.e. the measured frame interval.
  - `'nominal'` uses `frame_id` gaps × 1/fps. It is only valid for a camera with a fixed
    interval; FLIR cameras do not qualify.

  Velocities are differences over the time since the last *tracked* sample, so skipped,
  dropped or untracked frames don't distort them.
- **Smoothing:** a moving average over `smoothing_window` tracked samples (default 10).
- **Changing settings:** `video_thread.set_kinematics(smoothing_window=..., dt_mode=...,
  reset=True)`. The settings are saved as attributes of `/videoTracking`.
- **Numba:** the numeric core is compiled with `@njit(nogil=True)` when Numba is installed
  (about 1 µs per frame) and runs as plain Python otherwise (about 8 µs).

### Detectors and control (`phonotaxis/detectors.py`)

Detectors are configured, not subclassed. Each one runs inline (`video_thread.add_module(det)`)
or inside task logic (`det.process(obs)`). Edges are computed in capture time:
- `{name}in` and `{name}out`;
- `min_dwell_s`: the edge is emitted on the frame that completes the dwell, and `t_onset_ns`
  marks where the level changed;
- with no dwell, a visit that lasts one frame still gives `in` and `out`.

| Class | What it does |
|---|---|
| `ZoneDetector(zones, min_dwell_s)` | Circular and rectangular zones (the geometry from `VideoInterface`); frames where nothing is tracked count as outside |
| `ThresholdDetector(name, ranges, hysteresis, min_dwell_s)` | Every listed `Observation` variable inside its `(low, high)` range, with hysteresis; `.active` is the level |
| `ControlMapper(param, variable, mapping, ...)` | One variable (or `target_distance` / `target_bearing` once a target is set) mapped linearly or through a table; writes `{param: value}` to a `LatestValue` with the frame's id and capture time |

### Task logic (`phonotaxis/task.py`)

```python
from phonotaxis.task import TaskLogic
from phonotaxis.pipeline import Event, TaskOutput

class MyTask(TaskLogic):
    name = 'mytask'
    def declare_events(self):            # for the StateMatrix inputs
        return ['Goalin', 'Goalout']
    def on_reset(self, trial=None):      # a command: task.command('reset', trial=3)
        self.points = 0.0
    def step(self, obs):                 # obs.t_capture_s only, never the wall clock
        ...
        return TaskOutput(obs.frame_id, obs.t_capture_ns, events, vars={'points': self.points})

video_thread.add_task(MyTask())          # async lossless: every observation, in order
router = EventRouter(video_thread, inputs=['Goal'])
router.connect_state_machine(controller.state_machine)
```

- **Edge detection and latches** (fire once, dwell) belong in the task, not the GUI.
- **Events are emitted without checking the state machine's current state.** The state matrix
  decides which events matter in which state.
- **Commands** (`task.command(name, **kw)`):
  - thread-safe;
  - applied before the next observation;
  - recorded with the `frame_id` from which they took effect.
- **Batching:** the outputs do not depend on how observations are batched (tested).
- **Display:** `video_thread.task_updated(name, TaskOutput)` is emitted at the display rate for
  plots. `video_thread.task_output(name)` returns the newest output with its frame and age.
- **Saved data:** `append_to_file` writes:
  - `/videoTracking/events`: every event, with `frame_id`, `t_capture_ns`, `t_onset_ns`,
    `source` and `t_emit_ns`;
  - `/videoTracking/tasks/<name>`: one row per observation (`frame_id`, `t_capture_ns`, the
    task's `vars`), plus `commands/`.

### Events to the state machine

The `EventSink` records every event and passes it on.

**Routing.** `EventRouter(video_thread, inputs, event_offset)` numbers `{input}in` and
`{input}out` with the `StateMatrix` convention. It posts each event from the pipeline thread
that produced it, with `state_machine.post_event(index, t_capture_ns, t_capture_source,
frame_id)`. The event never passes through the GUI thread. It is forwarded only while the
state machine is active.

`VideoInterface` is an `EventRouter` whose zones are evaluated by a `ZoneDetector` in the
main chain, on every processed frame:
- The API is unchanged: `add_zone`, `get_events`, `connect_state_machine`, `zones`.
- When the state machine starts, the zones are re-armed, so an animal already inside gives
  an `in`.
- Without a video thread, `on_frame_processed(t, frame, points)` evaluates the zones on the
  given points, as before.

`via_gui=True` keeps the branch 3 path: `VideoThread.event_emitted`, a queued signal to the
GUI thread, then `process_input`.

**`post_event` / `process_input`** can be called from any thread:
- From the state machine's own thread, the call is direct, as before.
- From another thread, the event is queued to the state machine's thread and processed in
  order with its timers.
- **Where that thread is:**
  - By default the state machine lives in the GUI thread, so a queued event waits for the
    GUI's event loop.
  - `SessionController(threaded=True)` moves the state machine and its timers to a
    `ControlThread` (`phonotaxis/controlthread.py`). Events then never wait for the GUI.
- **Control calls** from other threads (`set_state_matrix`, `start`, `stop`, `force_state`,
  `pause`/`resume`, ...) are marshalled to the control thread and block until done.

**Logged with each event:** the controller logs `source_timestamp` (when the event happened
at its source: the frame's capture time, perf_counter ns, -1 if unknown) and
`t_capture_source`. Both are saved in `/events` next to `timestamp`.
`clock_pair_time` and `clock_pair_perf_counter_ns` (attributes) convert between the clocks.

**Thread affinity with `threaded=True`:**

| Connection | Runs in |
|---|---|
| Events (`post_event`, `process_input` from Arduino/emulator/video) | Control thread (queued) |
| Controller logging (`eventLogged`, `stateChanged`) | GUI thread (queued) |
| `outputChanged` → Arduino / emulator slots | Their thread (the GUI thread), queued: serial writes stay on the thread that already did them, so no lock is needed |
| `integerOutput` → `StreamingSoundPlayer` / `SoundPlayer` (plain callables) | Control thread, direct |

**Garbage collection:** `gui.create_app` installs `gcguard.GuiThreadGC` unless
`config.GC_IN_GUI_THREAD = False`. Python's cyclic collector then runs on a GUI-thread timer
instead of in whichever thread allocates. That avoids collector pauses in the pipeline and
audio threads, and the destruction of Qt objects off their thread, which can crash PyQt.

### Recorders: `select` and `transform`

`RecordWorker(select=..., transform=...)` and `video_thread.add_recorder(name, select,
transform)`:
- **`EveryNth(k)`** keeps frames with `frame_id % k == 0`, for example a 30 fps copy of a
  210 fps camera. Selection is by `frame_id`, so drops don't shift the grid, and drops are
  counted among the selected frames only.
- **`CropTransform(size, video_thread.tracker_center, update_every=1)`** crops the raw image
  around the last tracked centroid.
  - The crop is clamped inside the image, and zero-padded if needed, so every frame has the
    same size.
  - The sidecar gets `crop_x`, `crop_y`, `crop_w`, `crop_h` and `crop_center_frame_id`.

```python
video_thread.record_worker.select = EveryNth(7)                       # full frame, 30 fps
crop = video_thread.add_recorder('crop', transform=CropTransform(480, video_thread.tracker_center,
                                                                 update_every=7))
video_thread.start_recording(full_path, fps=30)
crop.start_recording(crop_path, fps=210)
```

---

## Frame IDs, Capture Time and Drops

### Frame identity

The capture worker numbers frames `0, 1, 2, ...` (`WorkerResult.frame_id`). Results derived
from a frame (`ProcessWorker` outputs) carry the same `frame_id` and share its `meta` dict,
so results from different workers can be matched to the same frame. `WorkerResult.timestamp`
is unchanged: the wall-clock (`time.time()`) arrival time, as saved in existing data files.

### Capture time and its source

`meta['t_capture_ns']` is the best estimate of when the frame was captured, on the
`timing.now_ns()` clock (`time.perf_counter_ns`, monotonic). `meta['t_capture_source']` says
where it came from (`timing.CaptureClock`, saved as an integer):

| Code | Name | When | How |
|---|---|---|---|
| 0 | `CAMERA` | The source provides a valid hardware timestamp | `hw + offset`; `ClockMapper` estimates the offset as the minimum of `arrival − hw` over 2 s, which follows clock drift |
| 1 | `HOST` | No hardware timestamp (OpenCV cameras), or an invalid one | `t_arrival_ns − config.CAMERA_LATENCY_OFFSET_MS` (default 0) |
| 2 | `FILE` | Video file (`FileCaptureWorker`) | `t0 + frame_id / file_fps`, deterministic |
| 3 | `SIDECAR` | Replay of a recording with a sidecar (later) | The original value |

Hardware timestamps are **validated frame by frame**: a missing, zero or non-increasing value,
or a jump of more than 1 s beyond the host interval, makes that frame `HOST`. The first
rejection prints one warning and every rejection is counted
(`capture_worker.clock.invalid_hw_count`). This usually means the camera's timestamp or chunk
data is not enabled.

The remaining fixed bias (exposure → timestamp, minimum transfer time) is calibrated per rig
with `devel/devel_e2e_latency.py`. Check a camera's timestamps with
`devel/devel_timestamp_quality.py --source aravis:0` (or `pyspin:0`, `cv2:0`).

**Measured on the rig camera** (FLIR Blackfly S USB3 via `AravisVideoSource`, 210 fps, 5 s,
2026-12-05): all frames `CAMERA`, no chunk data needed, no drops. Frame interval from hardware
timestamps 4.765 ms (SD < 0.001 ms, range 4.761–4.769 ms); from host arrival times the same
mean but SD 0.063 ms (range 4.53–5.09 ms); from `t_capture` SD 0.004 ms (small steps when the
`ClockMapper` offset updates). Transfer delay above the minimum: mean 0.15 ms, max 0.40 ms.

The other `meta` fields are `t_arrival_ns`, `hw_timestamp_ns`, `camera_frame_id` and
`source_index` (frame index in a file); unavailable values are `None`.

### Saved data

- `/videoTracking` gains `frame_id`, `t_capture_ns` and `t_capture_source` next to
  `timestamps`, `centroid_x` and `centroid_y`.
- `RecordWorker` writes a sidecar `<video>.frames.csv` with one row per written frame:
  `frame_id, camera_frame_id, t_capture_ns, t_capture_source, t_arrival_ns, hw_timestamp_ns,
  wall_time`.

### Drop counters

`VideoThread.drop_counts()` returns the frames lost at each point:

| Key | Meaning |
|---|---|
| `camera` | Gaps in the camera's frame counter (frames never delivered); `None` if the camera has no counter |
| `bus` | Items overwritten in each `ResultRingBuffer` subscription (`ResultRingBuffer.dropped`) |
| `skipped` | Inputs skipped by `latest_only` workers (`ProcessWorker.skipped_count`) |
| `recorder` | Frames lost before being written to video; also visible as `frame_id` gaps in the sidecar, and warned about when the file closes |

---

## Performance Notes & Tuning

### Queue depths

The default `maxsize` for bus subscriptions is 4 frames. Increase it for a slow or
bursty strategy to absorb transient jitter without dropping frames:

```python
# Custom subscription with a larger buffer
my_queue = video_thread.result_bus.subscribe('contour_tracker', maxsize=16)
```

When using `latest_only=True`, a larger queue just means more frames are available for the
worker to drain; only the newest is processed.

### `latest_only` vs. full queue

Use `latest_only=True` whenever your strategy is slower than the camera frame interval.
Use `latest_only=False` (the default) when you need every frame — for example, writing a
frame-accurate log or accumulating statistics that must not skip frames.

### Mask caching

`ContourTracker` caches its boolean mask after the first computation. Do not change mask
coordinates during a high-frequency tracking session — each change invalidates the cache and
triggers one recomputation. For a stationary arena, set the mask once at the start of the
session and leave it.

### FFmpeg encoder selection

`RecordWorker.initialize_writer` accepts an `encoder` string:
- `'h264_nvenc'` — NVIDIA GPU, fastest (default; falls back to `libx264` if the probe fails).
- `'h264_vaapi'` — Intel/AMD GPU.
- `'libx264'` — software CPU encoder, most compatible.

The fallback is printed once (`[RecordWorker] Encoder 'h264_nvenc' is not usable on this
machine; falling back to 'libx264'.`) — if you see it on the rig, check the NVIDIA driver.

### GIL and OpenCV

Python's GIL prevents true CPU parallelism between Python threads, but most of the heavy
work in this pipeline happens inside OpenCV's C++ engine and NumPy's compiled ufuncs, both of
which release the GIL during computation. The primary benefit of the multi-threaded design
is therefore **concurrency** (capture doesn't wait for processing; processing doesn't wait
for recording) rather than true parallelism — which is sufficient to achieve the measured
200+ FPS throughput.

---

## Benchmark Tool

`devel/benchmark_videothread.py` measures pipeline throughput and latency without requiring a
physical camera. It generates a temporary FFV1-encoded test video on-the-fly and replays it
through the full pipeline.

```bash
# Basic benchmark (5 seconds, 210 FPS target)
python devel/benchmark_videothread.py --duration 5 --fps 210

# With recording (adds FFmpeg overhead)
python devel/benchmark_videothread.py --duration 5 --fps 210 --record --encoder libx264

# With locomotion paradigm
python devel/benchmark_videothread.py \
    --video /path/to/session.avi \
    --paradigm locomotion_action_space \
    --fps 210 --record --encoder h264_nvenc
```

**Reported metrics:**
- Captured FPS / Processed FPS
- Pipeline drop rate (%)
- Locomotion worker drop rate (if paradigm enabled)
- Mean, p95, p99 capture-to-display latency
- Main chain: frames processed and skipped, budget, mean time of each step
- Per-hop latency from the probes (`timing.probes`): frame arrival → main chain start → main
  chain end → display emit → `frame_processed` slot (disable with `--no-probes`). Since branch
  2, emit and slot happen at display rate (60 Hz), so `arrival→main.end` is the pipeline
  latency that matters for events
- `VideoThread.drop_counts()`
- `--output-data` writes the frame log as CSV

`--gui-load MS` blocks the GUI thread for `MS` ms at random intervals (mean 200 ms), to show
how a busy GUI affects the tail.

### Latency probes

`phonotaxis.timing.probes` is a bounded, process-wide record of `(probe, frame_id, now_ns)`
stamps. It is disabled by default (each probe is then one attribute check). Built-in probes:
`arrival`, `<worker>.start` / `<worker>.end`, `emit`, `slot` (`VideoInterface`),
`statemachine.input`, `sound.play`, `sound.play_returned`. The last three are attributed to
the frame whose zone event caused them.

```python
from phonotaxis.timing import probes, summarize_ms
probes.enable()
# ... run ...
for hop, ms in probes.hops(['arrival', 'contour_tracker.end', 'slot', 'sound.play']).items():
    print(hop, summarize_ms(ms))
```

---

## Latency Budget

End-to-end latency from a visible change to sound output splits into four terms. The
software terms come from the probes (`devel/benchmark_videothread.py`, synthetic 1440×1080
video at 210 fps, measured 2026-12-05 on the development PC, not the rig). The camera and
sound terms need the rig: `devel/devel_e2e_latency.py` (LED → tone, oscilloscope) and
`devel/devel_timestamp_quality.py`.

| Term | From → to | Mean | p99 | How measured |
|---|---|---|---|---|
| Camera | photons → frame arrival | *rig* | *rig* | LED test (`led_cmd_to_t_capture_ms` with a `HOST` camera) |
| Pipeline | arrival → contour result | 1.31 ms | 2.56 ms | probes: `arrival→contour_tracker.end` |
| GUI / state machine | contour result → `frame_processed` slot | 0.25 ms | 1.03 ms | probes: `contour_tracker.end→slot` |
| (sum of the two) | arrival → slot | 1.56 ms | 3.52 ms | probes |
| — with a busy GUI (`--gui-load 20`) | arrival → slot | 1.81 ms | 11.21 ms (max 30.6) | probes |
| Sound | `play()` → sound card output | *rig* | *rig* | LED test minus the software terms; `devel_latency_test.py` |

With a busy GUI the tail grows in **every** hop, including the tracker's own processing time
(p99 2.1 → 2.8 ms, max 4.9 → 21 ms), and the frames processed in a 5 s run fell from 1099 to 948: the GUI
thread's Python code holds the GIL, which stalls the pipeline threads too. The slot →
`process_input` → `play()` hops run synchronously on the GUI thread and are measured by the LED
test.

---

## Module Reference

| Module | Key exports |
|---|---|
| `phonotaxis.videosource` | `VideoSource`, `CV2VideoSource` |
| `phonotaxis.resultbus` | `WorkerResult`, `ResultBus`, `ResultRingBuffer`, `SharedBuffer` |
| `phonotaxis.videoworkers` | `CaptureWorker`, `FileCaptureWorker`, `ContourTracker`, `ProcessWorker`, `RecordWorker`, `EveryNth`, `CropTransform` |
| `phonotaxis.videomodule` | `VideoThread`, `EventRouter`, `VideoInterface`, `VideoThreadBlackDetect` |
| `phonotaxis.pipeline` | `Module`, `MainChain`, `AsyncLatest`, `AsyncLossless`, `FrameLog`, `Observation`, `Event`, `TaskOutput`, `EventSink` |
| `phonotaxis.kinematics` | `Kinematics`, `KinematicsState`, `kinematics_core` |
| `phonotaxis.detectors` | `ZoneDetector`, `ThresholdDetector`, `EdgeDetector`, `ControlMapper` |
| `phonotaxis.task` | `TaskLogic`, `run_task` |
| `phonotaxis.controlthread` | `ControlThread` |
| `phonotaxis.gcguard` | `GuiThreadGC`, `install` |

For the full state-machine and paradigm-file structure, see:
- [`docs/state_matrix_guide.md`](state_matrix_guide.md) — event/transition model
- [`docs/paradigm_guide.md`](paradigm_guide.md) — end-to-end paradigm file structure (if present)
- `examples/` — runnable demonstrations (`example_video_tracking.py`, `example_initzone_and_ports.py`)
