# Refactor ProcessWorker to a Generic, Composition-Based Worker

## Problem

Every new analysis stage in the video pipeline currently requires writing a bespoke worker class from scratch (e.g., the existing `ProcessWorker` for contour tracking, `LocomotionProcessWorker` for kinematics). Each must independently handle:

- Reading from a `SharedFrameBuffer` / polling a `ResultBuffer`
- Running a processing loop with proper timeout/sleep
- Writing results to a `ResultBuffer`
- Thread lifecycle (`running` flag, `stop()`)
- Synchronization with other workers (e.g., monkey-patching `process_frame` to intercept orientations)

This leads to duplicated boilerplate, fragile inter-worker coupling (the `_wrap_primary_process_frame` hack in [LocomotionProcessWorker](file:///home/jaralab/src/ptparadigms/locomotion_processor.py#L290-L302)), and a steep learning curve for anyone adding a new analysis stage.

### Current Pain Points

1. **Boilerplate duplication**: Every worker re-implements `run()`, `stop()`, buffer read/write loops, and the `running` flag.
2. **Fragile inter-worker communication**: `LocomotionProcessWorker` reaches into the primary worker's `result_buffer._lock` and `_result` internals ([line 312](file:///home/jaralab/src/ptparadigms/locomotion_processor.py#L310-L312)) — a tight coupling to private implementation details that will break if the buffer changes.
3. **No standard notification mechanism**: Workers that need to react to another worker's results have no clean pub/sub channel; they resort to polling internal state or monkey-patching methods.
4. **Inheritance-oriented assumptions**: The `add_process_worker` docstring says ["Registers an additional ProcessWorker subclass"](file:///home/jaralab/src/phonotaxis/phonotaxis/videomodule.py#L199), implying an inheritance model that won't scale.

## Goals

1. **Single generic `ProcessWorker`** class that handles all buffer I/O, lifecycle, and synchronization plumbing.
2. **Composition over inheritance**: Users inject processing logic as a callable *strategy* — no subclassing required.
3. **First-class inter-worker notification**: A pub/sub `ResultBus` so downstream workers can subscribe to upstream results without reaching into private internals.
4. **Preserve public API**: `VideoThread`, `VideoInterface`, paradigm scripts, and existing tests continue to work without modification.
5. **Cython readiness**: Keep worker internals as typed plain-Python/NumPy — no Qt dependencies inside workers.

---

## Architecture Overview

```mermaid
graph LR
    subgraph "CaptureWorker (Thread 1)"
        A[cv2.VideoCapture.read] --> B1[raw_buffer_1]
        A --> B2[raw_buffer_N]
        A --> BR[record_buffer]
    end

    subgraph "ProcessWorker 1: contour tracking"
        B1 --> PW1["strategy=contour_tracker(frame)"]
        PW1 --> RB1[result_buffer_1]
        RB1 -.-> BUS["ResultBus (pub/sub)"]
    end

    subgraph "ProcessWorker 2: kinematics"
        BUS -.->|subscribe| PW2["strategy=loco_processor(msg)"]
        PW2 --> RB2[result_buffer_2]
    end

    subgraph "RecordWorker (Thread)"
        BR --> RW[FFMPEG write]
    end

    subgraph "VideoThread (Qt coordinator)"
        RB1 --> VT[emit frame_processed]
        RB2 --> VT
    end
```

### Key Design Concepts

**Strategy injection**: A `ProcessWorker` receives a `process_fn` callable (or any object implementing `__call__`) at construction time. The worker's `run()` loop handles all buffer plumbing and calls `process_fn(timestamp, frame)` — or for bus-driven workers, `process_fn(message)`.

**Two input modes**: A worker is configured with *either*:
- A `SharedFrameBuffer` (raw frames from capture), *or*
- A `ResultBus` subscription (results from another worker)

This cleanly replaces the current hack where `LocomotionProcessWorker` polls the primary worker's internal `_result`.

**ResultBus**: A lightweight thread-safe pub/sub channel. When a worker writes to its `ResultBuffer`, the buffer also publishes to the bus. Subscribers receive copies without blocking the publisher.

---

## User Review Required

> [!IMPORTANT]
> **`ResultBuffer` signature change**: The current `ResultBuffer.try_write_result` has a hardcoded 4-argument signature `(timestamp, processed_frame, points, contour)`. The new design generalizes this to accept arbitrary result dicts/tuples via a `WorkerResult` dataclass, so different strategies can produce different outputs. The primary contour-tracking strategy will still emit the same 4 fields, preserving signal compatibility — but internally the buffer stores `WorkerResult` objects. This is a **breaking change to `ResultBuffer`'s internal API** (callers that directly access `_result` fields will need to update).

> [!IMPORTANT]
> **LocomotionProcessWorker migration**: The existing `LocomotionProcessWorker` in `ptparadigms/locomotion_processor.py` will need to be migrated to use the new `ProcessWorker` + strategy pattern. The monkey-patching of `process_frame` ([lines 290-302](file:///home/jaralab/src/ptparadigms/locomotion_processor.py#L290-L302)) and direct internal buffer access ([lines 310-312](file:///home/jaralab/src/ptparadigms/locomotion_processor.py#L310-L312)) will be replaced by a `ResultBus` subscription. This migration touches code in `ptparadigms/`, not just `phonotaxis/`.

## Open Questions

> [!IMPORTANT]
> **Should the `ResultBus` support multiple subscribers per publisher?** The current design allows it (e.g., both a kinematics worker and a future pose-estimation worker could subscribe to the contour-tracking worker's results). Please confirm this fan-out pattern is desired, or whether 1:1 is sufficient.

> [!IMPORTANT]
> **Should `ProcessWorker` support an `on_start()` / `on_stop()` hook?** Some strategies may need initialization (e.g., loading a model) or cleanup. These would be optional callables injected alongside `process_fn`. Alternatively, the strategy callable can be a class with `__call__` and do its own setup in `__init__`. Please advise on preference.

> [!IMPORTANT]
> **Orientation intercept**: The current `LocomotionProcessWorker` intercepts `process_frame` to capture orientation data that the primary worker computes but doesn't surface in the `ResultBuffer`. Should the contour-tracking strategy be updated to include orientations in its published result (making them available on the bus), or should we keep a separate mechanism? Including orientations in the result is simpler and removes the monkey-patch entirely.

---

## Proposed Changes

### ResultBus — new inter-worker notification channel

#### [NEW] [resultbus.py](file:///home/jaralab/src/phonotaxis/phonotaxis/resultbus.py)

A thread-safe pub/sub channel for `WorkerResult` messages. Publishers push results; subscribers receive copies via a bounded queue.

```python
@dataclass
class WorkerResult:
    """Generic container for any worker's output."""
    timestamp: float
    data: dict          # Strategy-specific payload
    worker_name: str    # Identifies the source worker

class ResultBus:
    """Thread-safe pub/sub for inter-worker result sharing."""
    
    def __init__(self):
        self._subscribers: Dict[str, List[queue.Queue]] = {}
        self._lock = threading.Lock()
    
    def subscribe(self, worker_name: str, maxsize: int = 4) -> queue.Queue:
        """Subscribe to results from a named worker. Returns a Queue."""
        ...
    
    def publish(self, result: WorkerResult):
        """Push result to all subscribers of result.worker_name."""
        ...
```

**Design rationale**: Using `queue.Queue` (stdlib, thread-safe, bounded) per subscriber gives natural backpressure — if a slow subscriber's queue fills up, the oldest result is silently dropped (matching the frame-drop policy used elsewhere). No Qt dependencies.

---

### ProcessWorker — refactored to generic composition-based class

#### [MODIFY] [videoworkers.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videoworkers.py)

The current `ProcessWorker` (lines 44-163) is refactored into a generic worker that delegates all domain logic to an injected strategy callable.

```python
class ProcessWorker:
    """
    Generic video-pipeline worker. Handles buffer I/O, lifecycle,
    and inter-worker notification. Domain logic is injected as a
    strategy callable.
    
    Two input modes:
      1. Frame mode: reads from a SharedFrameBuffer (raw frames)
         strategy signature: (timestamp, frame) -> dict
      2. Bus mode: subscribes to a ResultBus topic
         strategy signature: (WorkerResult) -> dict
    
    Output is always written to a ResultBuffer and optionally
    published to a ResultBus for downstream workers.
    """
    
    def __init__(self,
                 strategy: Callable,
                 result_buffer: ResultBuffer,
                 *,
                 name: str = 'worker',
                 # Frame mode (mutually exclusive with bus_subscription)
                 raw_buffer: Optional[SharedFrameBuffer] = None,
                 # Bus mode
                 bus: Optional[ResultBus] = None,
                 subscribe_to: Optional[str] = None,
                 # Optional: publish own results to bus
                 publish_to_bus: Optional[ResultBus] = None,
                 # Lifecycle hooks
                 on_start: Optional[Callable] = None,
                 on_stop: Optional[Callable] = None):
        ...
    
    def run(self):
        """Main loop — reads input, calls strategy, writes output."""
        if self._on_start:
            self._on_start()
        while self.running:
            if self.raw_buffer is not None:
                # Frame mode
                item = self.raw_buffer.read_blocking(timeout=0.05)
                if item is None:
                    continue
                timestamp, frame = item
                result_data = self.strategy(timestamp, frame)
            else:
                # Bus mode
                try:
                    msg = self._subscription_queue.get(timeout=0.05)
                except queue.Empty:
                    continue
                result_data = self.strategy(msg)
                timestamp = msg.timestamp
            
            if result_data is not None:
                result = WorkerResult(
                    timestamp=timestamp,
                    data=result_data,
                    worker_name=self.name
                )
                self.result_buffer.try_write_result(result)
                if self._publish_bus is not None:
                    self._publish_bus.publish(result)
        
        if self._on_stop:
            self._on_stop()
    
    def stop(self):
        self.running = False
```

#### Contour-tracking strategy — extracted from current ProcessWorker

The existing `process_frame`, `apply_mask`, `apply_circular_mask`, `apply_rectangular_mask` methods are extracted into a **`ContourTracker`** class (a callable strategy object):

```python
class ContourTracker:
    """
    Stateful strategy for contour-based dark-object tracking.
    Extracted from the original ProcessWorker.process_frame logic.
    Implements __call__ so it can be injected into ProcessWorker.
    """
    def __init__(self, threshold: int, minarea: int, tracking: bool = True):
        self.threshold = threshold
        self.minarea = minarea
        self.tracking = tracking
        self.mask_enabled = False
        self.mask_coords = None
        self.mode = 'grayscale'
    
    def __call__(self, timestamp: float, frame: np.ndarray) -> dict:
        """Process a single frame. Returns result dict."""
        if not self.tracking:
            return {
                'processed_frame': frame,
                'points': (),
                'contour': None,
                'orientations': (0.0,)
            }
        # ... existing mask + threshold + contour logic ...
        return {
            'processed_frame': processed_frame,
            'points': points,
            'contour': largest_contour,
            'orientations': orientations
        }
    
    # Mask methods remain as instance methods on ContourTracker
    def set_circular_mask(self, coords): ...
    def set_rectangular_mask(self, coords): ...
    def disable_mask(self): ...
    def apply_mask(self, frame): ...
```

**Key benefit**: The contour-tracking logic is now a self-contained, testable object that can be swapped out for any other strategy (pose estimation, behavioral segmentation, etc.) without touching the `ProcessWorker` plumbing.

---

### ResultBuffer — generalized

#### [MODIFY] [sharedbuffer.py](file:///home/jaralab/src/phonotaxis/phonotaxis/sharedbuffer.py)

The `ResultBuffer` is updated to store `WorkerResult` objects instead of a hardcoded 4-tuple:

```python
class ResultBuffer:
    """Lock-protected buffer for a ProcessWorker to pass results back to the coordinator."""
    
    def __init__(self):
        self._lock = threading.Lock()
        self._result: Optional[WorkerResult] = None
    
    def try_write_result(self, result: WorkerResult):
        with self._lock:
            self._result = result
    
    def try_read_result(self) -> Optional[WorkerResult]:
        with self._lock:
            res = self._result
            self._result = None
            return res
```

---

### VideoThread — updated coordinator

#### [MODIFY] [videomodule.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videomodule.py)

The `VideoThread` coordinator is updated to:

1. **Create a `ContourTracker` strategy** and inject it into the primary `ProcessWorker`.
2. **Create a `ResultBus`** and wire it up for inter-worker communication.
3. **Update result draining** to unpack `WorkerResult.data` dicts into the existing signal signature `(timestamp, frame, points, contour)`, preserving backward compatibility.
4. **Update `add_process_worker()`** to accept a generic `ProcessWorker` (configured with any strategy) rather than expecting a subclass.

##### Updated `__init__` sketch:

```python
# Create strategy (replaces direct ProcessWorker construction)
self.contour_tracker = ContourTracker(self.threshold, self.minarea, tracking=self.tracking)
self.contour_tracker.mode = self._mode

# Create bus for inter-worker communication
self.result_bus = ResultBus()

# Create primary process worker
primary_worker = ProcessWorker(
    strategy=self.contour_tracker,
    result_buffer=self.result_buffer,
    name='contour_tracker',
    raw_buffer=self.raw_buffer,
    publish_to_bus=self.result_bus
)
self.process_workers.append(primary_worker)
```

##### Updated result draining in `run()`:

```python
result = worker.result_buffer.try_read_result()
if result is not None:
    data = result.data
    timestamp = result.timestamp
    processed_frame = data.get('processed_frame')
    points = data.get('points', ())
    contour = data.get('contour')
    self.store_tracking_data(timestamp, points)
    self.frame_processed.emit(timestamp, processed_frame, points, contour)
```

##### Updated forwarding methods:

Methods like `set_threshold()`, `set_minarea()`, `set_circular_mask()` now delegate to `self.contour_tracker` (the strategy object) instead of `self.process_workers[0]`:

```python
def set_threshold(self, threshold):
    self.threshold = threshold
    self.contour_tracker.threshold = threshold

def set_circular_mask(self, coords):
    self.contour_tracker.set_circular_mask(coords)
```

---

### LocomotionProcessWorker — migrated to new pattern

#### [MODIFY] [locomotion_processor.py](file:///home/jaralab/src/ptparadigms/locomotion_processor.py)

The `LocomotionProcessWorker` class is replaced with a simple strategy callable that subscribes to the contour tracker's `ResultBus` output:

```python
class LocomotionStrategy:
    """
    Strategy callable for kinematic processing.
    Subscribes to contour-tracker results via ResultBus
    (no monkey-patching or internal buffer access needed).
    """
    def __init__(self, processor: LocomotionProcessor):
        self.processor = processor
        self.state_lock = threading.Lock()
        self.latest_state: Optional[LocomotionState] = None
    
    def __call__(self, msg: WorkerResult) -> dict:
        """Process a contour-tracker result message."""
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
        with self.state_lock:
            return self.latest_state
```

##### Updated paradigm integration:

```python
# In locomotion_action_space.py __init__:
from phonotaxis.videoworkers import ProcessWorker
from phonotaxis.resultbus import ResultBus

# Create locomotion strategy
self.loco_strategy = LocomotionStrategy(self.processor)

# Create bus-driven worker (subscribes to contour_tracker results)
loco_result_buffer = ResultBuffer()
self.loco_worker = ProcessWorker(
    strategy=self.loco_strategy,
    result_buffer=loco_result_buffer,
    name='locomotion',
    bus=self.video_thread.result_bus,
    subscribe_to='contour_tracker'
)

# Register with VideoThread (creates thread, wires buffer)
self.video_thread.add_process_worker(self.loco_worker)
```

This eliminates:
- The `_wrap_primary_process_frame` monkey-patch
- Direct access to `primary_worker.result_buffer._lock` / `._result`
- The standalone `LocomotionProcessWorker.run()` loop (now handled by generic `ProcessWorker`)

---

### Tests

#### [MODIFY] [test_videothread.py](file:///home/jaralab/src/phonotaxis/tests/test_videothread.py)

The existing `test_process_worker_process_frame` test needs to be updated since `process_frame` moves to `ContourTracker`:

```python
def test_contour_tracker_process_frame():
    tracker = ContourTracker(threshold=128, minarea=10, tracking=True)
    frame = np.ones((100, 100), dtype=np.uint8) * 255
    frame[40:60, 40:60] = 0
    
    result = tracker(0.0, frame)
    
    assert result['points'] != ((-1,-1),)
    assert abs(result['points'][0][0] - 50) < 5
    assert abs(result['points'][0][1] - 50) < 5
    assert result['contour'] is not None
```

New tests to add:
- `test_result_bus_pub_sub` — verify publish/subscribe delivers messages
- `test_result_bus_multiple_subscribers` — verify fan-out
- `test_process_worker_frame_mode` — verify generic worker with a trivial strategy reads from buffer and writes to result
- `test_process_worker_bus_mode` — verify generic worker subscribes and processes bus messages
- `test_worker_result_dataclass` — verify WorkerResult serialization

---

## File Summary

| File | Action | Description |
|---|---|---|
| [resultbus.py](file:///home/jaralab/src/phonotaxis/phonotaxis/resultbus.py) | **NEW** | `WorkerResult` dataclass + `ResultBus` pub/sub channel |
| [videoworkers.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videoworkers.py) | **MODIFY** | Refactor `ProcessWorker` to generic composition-based class; extract `ContourTracker` strategy |
| [sharedbuffer.py](file:///home/jaralab/src/phonotaxis/phonotaxis/sharedbuffer.py) | **MODIFY** | Generalize `ResultBuffer` to store `WorkerResult` objects |
| [videomodule.py](file:///home/jaralab/src/phonotaxis/phonotaxis/videomodule.py) | **MODIFY** | Update `VideoThread` to use `ContourTracker` strategy + `ResultBus` |
| [locomotion_processor.py](file:///home/jaralab/src/ptparadigms/locomotion_processor.py) | **MODIFY** | Replace `LocomotionProcessWorker` with `LocomotionStrategy` + generic `ProcessWorker` |
| [locomotion_action_space.py](file:///home/jaralab/src/ptparadigms/locomotion_action_space.py) | **MODIFY** | Update paradigm to use new worker registration pattern |
| [test_videothread.py](file:///home/jaralab/src/phonotaxis/tests/test_videothread.py) | **MODIFY** | Update existing test + add new tests for ResultBus, generic worker, etc. |

---

## Verification Plan

### Automated Tests

```bash
pytest tests/test_videothread.py -v    # Updated + new tests
pytest tests/ -v                        # Full regression suite
```

### Manual Verification

- Run existing paradigm scripts and verify:
  - Video displays without lag
  - Contour tracking + overlay works as before
  - Threshold/minarea sliders update in real time
  - Recording produces a valid video file
- Run `locomotion_action_space.py` and verify:
  - Kinematics are computed correctly (velocity, heading, angular velocity plots update)
  - No monkey-patching errors or internal buffer access violations
  - Goal detection fires correctly
