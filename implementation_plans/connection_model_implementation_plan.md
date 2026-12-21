# Implementation plan: modules, connection types and outputs that bypass the GUI

*Written 2026-12-05.*

**Status (2026-12-05).** All branches are local; none is pushed yet.

| Branch | Repository | Commit | State |
|---|---|---|---|
| `video/recorder-sessions` | phonotaxis | `4f2baa6` | Done |
| `docs/claude-md-branch-rule` | phonotaxis | `f59cfe6` | Done |
| `video/1-frame-timing` | phonotaxis | `924d320`, `1f4482d` | Done. Based on the recorder branch, with `camera_control` merged in (`bcf9b2f`). The LED test script is written but not yet run on hardware. |
| `video/1-frame-timing` | ptparadigms | `be17bb5` | Done. From `rza_ptparadigms`. Aravis checked on the rig's FLIR camera; PySpin not run. |
| `audio/streaming-engine` | phonotaxis | `8d6bdfd` | Done. From `main`; merges cleanly with branch 1. Not yet measured on the rig's sound card. |
| `video/2-main-chain` | phonotaxis | `d3da3f1` | Done. Stacked on branch 1, with `audio/streaming-engine` merged in. |
| `video/3-observation-task` | phonotaxis | `b33933f`, `a6ed042` | Done. Kinematics, detectors, `TaskLogic`, `EventSink`, `EventRouter`, recorder selection and crop. |
| `video/3-observation-task` | ptparadigms | `e8aea1e` | Done. `LocomotionTask`; `locomotion_processor.py` removed. Clickbait port and tests are written but untracked, because `.gitignore` excludes `clickbait*` and `tests/` (see below). |
| `video/4-outputs` | phonotaxis | `d443c0b`, `028433c` | Done. `post_event` with source time, `ControlThread` (opt-in through `THREADED_STATE_MACHINE`), sound steering, `GuiThreadGC`. |
| `video/4-outputs` | ptparadigms | `9af8bdf` | Done. Locomotion uses the streaming player and the optional control thread. |

Still untracked in ptparadigms (excluded by the user's `.gitignore`): `clickbait_task.py`, `clickbait_loco_timeout.py` (ported), `tests/` (with reference copies of the old processors in `tests/reference/`).

Not yet checked on hardware: the LED e2e test (`devel/devel_e2e_latency.py --path chain --threaded`), the rig sound card with `StreamingSoundPlayer`, PySpin timestamps, and performance benchmarks on an otherwise idle PC.

This plan implements the architecture in `perception_task_separation_recommendation.md`
(modules joined by four connection types; one clocked main chain per camera). It replaces
the branch plan in `video_pipeline_refactor_plan.md`, which was written for a single
synchronous pipeline. That plan's checks of the review, its measurements and its risk notes
still apply. Its branch contents are reorganized here.

It follows the order in `updated_video_architecture_review.md`: timing first, then the main
chain, then outputs, then SLEAP. It adds one requirement: **cameras without hardware
timestamps must work everywhere**, and every saved time must say where it came from.

---

## 0. Before starting

1. **Recorder fixes: branch `video/recorder-sessions`, a separate PR.** Done locally (commit
   `4f2baa6`, not yet pushed): the recorder work that was uncommitted on `main` was moved here.
   Nothing is committed directly to `main`. The work is:
   - `RecordWorker` recording sessions bounded by capture timestamps;
   - ffmpeg opened and closed only on the record thread;
   - probing the encoder, with fallback to `libx264`;
   - write failures abort the file, with an error;
   - `tests/test_recordworker.py`;
   - the updated benchmark table and recorder section in `docs/video_pipeline_guide.md`;
   - a help-string fix in `devel/benchmark_videothread.py`.

   These are recorder bug fixes, not frame timing, so they get their own PR. **Branch 1 is
   stacked on it**, because branch 1 changes the same `RecordWorker` code (sidecar, drop
   counts). **Note for branch 1:** a session's start and end times come from `time.time()` and are compared with
   each frame's `WorkerResult.timestamp`. When capture times move to `perf_counter`, both sides
   of that comparison must switch to the same clock. Baseline: 216 tests pass
   (`QT_QPA_PLATFORM=offscreen uv run --with pytest --with pytest-qt pytest tests/`).
2. **Merge `camera_control` into `main` through its own PR, before branch 1 starts.** It is one
   commit (`b534df8`) that adds:
   - `VideoSource.__init__`;
   - the `exposure`/`gain` properties and `set_fps`/`set_exposure`/`set_gain`;
   - the CV2 implementations of these;
   - one test.

   `ptparadigms/custom_videosources.py` (branch `rza_ptparadigms`) already calls
   `super().__init__()` and implements these methods, so it depends on this merge. Branch 1
   extends the same base class.

   Once it is merged, rebase `video/recorder-sessions` onto `main`. No conflict is expected:
   `camera_control` touches `videosource.py` and `test_videothread.py`, and the recorder branch
   touches `videoworkers.py`, the docs, the benchmark and its own test. Branch 1 then starts from
   `video/recorder-sessions` and includes both.
3. **`docs/claude-md-branch-rule`** (commit `f59cfe6`, not yet pushed): adds the "never commit
   directly to `main`" rule to `CLAUDE.md`. It is a separate PR from `main`, independent of
   everything else.
4. **Companion branches in `ptparadigms`.** Each branch below that changes an API that
   `ptparadigms` uses gets a branch of the same name there, started from `rza_ptparadigms`.

## Branches

```
main (+ camera_control merged)
 ├─ docs/claude-md-branch-rule                     (independent PR)
 ├─ video/recorder-sessions ── video/1-frame-timing ── video/2-main-chain ── video/3-observation-task ── video/4-outputs
 │                                                                                                         ▲
 └─ audio/streaming-engine ────────────────────────────────────────────────────────────────────────────────┘ (merged before 4)
```

- **The video branches are stacked**, starting with `video/recorder-sessions`. Open one PR per
  branch, each based on the branch before it, and merge them in order.
  - When `video/recorder-sessions` merges and its branch is deleted, GitHub retargets branch
    1's PR to `main` automatically.
  - If a lower branch changes during review, rebase the branches above it in order (1 onto the
    recorder branch, 2 onto 1, and so on).
- `audio/streaming-engine` doesn't depend on the video work. **Decided: it starts now, in
  parallel with branch 1.** Branch 4 connects it.
- **Every branch keeps the API that paradigms use working:**
  - `VideoThread` (`set_threshold`, masks, `mode`, `start/stop_recording`, `paused`,
    `append_to_file`);
  - the `frame_processed` signal;
  - `add_process_worker`;
  - `VideoInterface`;
  - `SoundPlayer`.

  So `examples/` and the existing paradigms run on every intermediate branch.
- **Branch sizes:**

  | Branch | Size | Risk |
  |---|---|---|
  | 1 | small | low |
  | Audio | medium | low; independent |
  | 2 | large | the core of the work |
  | 3 | medium | low; mostly moving code |
  | 4 | medium | the state machine's thread is the riskiest change |

---

## Branch 1: `video/1-frame-timing`: frame IDs, capture time, drop counts, measurement

*Based on `video/recorder-sessions`, after `camera_control` has been merged into `main` and the
recorder branch has been rebased onto it.*

**Goal:** every frame has an ID and a capture time, with a known source for that time, whether
or not the camera has hardware timestamps. Drops are counted. End-to-end latency is measured.
The threading doesn't change.

### 1.1 Clock convention: new `phonotaxis/timing.py`
- `now_ns() = time.perf_counter_ns()` (monotonic) for every time used in the pipeline and for
  latency.
- `time.time()` stays in the data already saved (controller events, `/videoTracking`), so
  existing files keep their meaning. New saved fields document their clock.

### 1.2 Frames with optional hardware metadata: `videosource.py`
This is a small extension of the `VideoSource` from `camera_control`:

```python
@dataclass(slots=True)
class FrameInfo:
    ok: bool
    image: np.ndarray | None
    t_arrival_ns: int                  # host, when read returned (always present)
    hw_timestamp_ns: int | None = None # camera clock, if the camera provides it
    camera_frame_id: int | None = None # camera counter, if provided
    source_index: int | None = None    # frame index in a file

class VideoSource:
    provides_hw_timestamps: bool = False   # class attribute; True only where implemented
    provides_frame_ids: bool = False

    def read_frame(self) -> FrameInfo:     # default: wraps read()
        ok, img = self.read()
        return FrameInfo(ok, img, now_ns())
```

- No existing source has to change: `read()` stays the required method and `read_frame()` has a
  default.
- `CV2VideoSource` overrides `read_frame` only to fill `source_index` for files. It doesn't
  report a hardware timestamp: `CAP_PROP_POS_MSEC` on webcams depends on the backend and is
  unreliable.
- **Companion branch (`ptparadigms/custom_videosources.py`).** The rig cameras are FLIR
  Blackfly S **USB3** (BFS-U3-16S2M-CS), which support chunk data. Both drivers can read the
  timestamp in two ways:
  - **The image's own metadata** (no chunk data needed): the U3V protocol sends a leader
    before each image that carries a camera timestamp and a block (frame) ID.
    - Aravis exposes them as `buffer.get_timestamp()` and `buffer.get_frame_id()`.
    - Spinnaker exposes them as `GetTimeStamp()` and `GetFrameID()`.
  - **Chunk data:** `ChunkTimestamp` and `ChunkFrameID`, appended to the image by the camera.
    - In Aravis, enable it with GenICam features: `ChunkModeActive = True`, then
      `ChunkSelector = Timestamp` / `FrameID` with `ChunkEnable = True` (or
      `camera.set_chunks("Timestamp,FrameID")`). Read it with
      `camera.create_chunk_parser().get_integer_value(buffer, "ChunkTimestamp")`.
    - In PySpin, enable the same features and read
      `image.GetChunkData().GetTimestamp()`.

  Use the image's own metadata by default, since it needs no camera configuration, and fall
  back to chunk data. `devel_timestamp_quality.py` (1.6) checks both on the rig camera, with
  each driver, and confirms the camera clock's units (expected: ns).
  - `AravisVideoSource.read_frame`: the timestamp and frame ID as above, plus
    `buffer.get_system_timestamp()` as `t_arrival` if it is valid.
  - `PySpinVideoSource.read_frame`: the same, from `GetTimeStamp()`/`GetFrameID()` or the
    chunk data.
  - `open()` tries to enable chunk data when it is configured, and keeps going without it if
    that fails. Run-time validation (1.3) catches a timestamp that stays at 0.
  - Document in each source's docstring whether the timestamp marks the start or the end of
    exposure. On the Blackfly S it is latched at the start of exposure; confirm this with the
    LED test.

### 1.3 Capture time, with or without hardware timestamps: `timing.py`
Every frame gets one `t_capture_ns` on the host's `perf_counter` clock, plus a
`t_capture_source` code that is saved with it:

| `t_capture_source` | When | How `t_capture_ns` is computed |
|---|---|---|
| `CAMERA` | `hw_timestamp_ns` is present and valid | `hw_timestamp_ns + offset`. A `ClockMapper` estimates `offset` as the minimum of `t_arrival − hw` over a sliding window of about 2 s, and tracks drift. |
| `HOST` | No hardware timestamp (CV2 webcams, and cameras where chunk data is off) | `t_arrival_ns − CAMERA_LATENCY_OFFSET_MS` (from `config.py`; default 0) |
| `FILE` | Video file without a sidecar | `source_index / fps` on a synthetic clock (deterministic) |
| `SIDECAR` | Replay of a recording that has a sidecar | The original `t_capture_ns` from the sidecar |

- **Validation at run time, not trust:** a source that claims hardware timestamps but returns 0,
  values that don't increase, or jumps larger than 1 s is switched to `HOST` with one
  warning. The switch is counted and recorded in the log. So a misconfigured camera degrades,
  it doesn't fail.
- **What `HOST` costs:** `dt` has the jitter of USB and the driver (measure it in 1.6). The
  `Kinematics` module in branch 3 therefore takes a `dt_mode`:
  - `'timestamp'` (default) uses the measured frame interval, i.e. `t_capture` differences.
  - `'nominal'` uses `frame_id` gaps × 1/fps. It is kept as an option, but it is **not** valid
    for the rig's FLIR cameras, whose frame intervals fluctuate. It's only for a camera that
    is shown to have a fixed interval.

  Both are tested. The mode is saved with the session.
- **Optional later improvement, not in this branch:** for `HOST` sources, fit
  `t_arrival` against the frame counter with the same `ClockMapper`. This removes most of the
  jitter. It goes in only if 1.6 shows that the jitter matters.

### 1.4 Frame IDs through the current workers: `resultbus.py`, `videoworkers.py`
- `WorkerResult` gains optional fields `frame_id: int | None = None` and `meta: dict` (clock
  fields and `t_capture_source`). The defaults keep every existing constructor valid.
- `CaptureWorker` and `FileCaptureWorker`:
  - call `read_frame()`;
  - assign a `frame_id` that increases by one per frame;
  - fill `meta`.
- `ProcessWorker` copies `frame_id` and `meta` to its output.
- **Drop counters:**
  - camera-level drops, from gaps in `camera_frame_id` when the camera provides it (counted
    as "unknown" otherwise);
  - `ResultRingBuffer.dropped`, incremented in `put_nowait` when it overwrites.

### 1.5 Recorder: visible drops and a sidecar
- `RecordWorker` counts written-frame gaps and warns at the end of a recording.
- It writes `<video>.frames.csv` with one row per written frame: `frame_id`,
  `camera_frame_id`, `t_capture_ns`, `t_capture_source`, `t_arrival_ns`, `hw_timestamp_ns`,
  `wall_time`.
- The queue size is set from fps (2 s of frames by default). Document its memory cost.
- The sidecar is also the input for replay in branch 2.

### 1.6 Measure
- **Software probes:** `now_ns()` stamps at each of these points, kept in a bounded ring keyed
  by `frame_id` and dumped at the end:
  - frame arrival;
  - stage start and end;
  - `VideoThread` emit;
  - `VideoInterface` slot;
  - `StateMachine.process_input`;
  - the sound `play()`.
- **Benchmark:** `devel/benchmark_videothread.py` reports a breakdown per hop (mean, p95, p99,
  max). A `--gui-load` flag blocks the GUI thread for N ms at random intervals.
- **Timestamp quality, new `devel/devel_timestamp_quality.py`:** for each rig camera, report
  - which `t_capture_source` it gets;
  - the jitter of `diff(t_capture)` against `1/fps`;
  - the transfer delay `t_arrival − t_capture`.

  This decides whether `HOST` needs the smoothing in 1.3.
- **Hardware test, new `devel/devel_e2e_latency.py`:**
  - An LED driven by an Arduino output is in the camera's view.
  - A brightness detector produces an event, and the state machine plays a tone.
  - Record the LED pin and the sound card output on the oscilloscope or the line-in.
  - Run about 200 trials, with `SoundPlayer` and `AlsaPlayer`, at 210 fps.
  - The same test calibrates `CAMERA_LATENCY_OFFSET_MS` for each camera.

**Tests:**
- `frame_id` increases by one per frame and survives two chained `ProcessWorker`s.
- `ClockMapper` recovers a known offset and drift from synthetic data with jitter.
- **Fake sources:**
  1. no hardware timestamps → `HOST`;
  2. valid hardware timestamps → `CAMERA`;
  3. hardware timestamps that are 0 or go backward → falls back to `HOST`, with one warning
     and a counted switch.
- The recorder sidecar has one row per written frame, and its gaps match the drop count.
- The `camera_control` test still passes.

**Done when:** a latency table in `docs/video_pipeline_guide.md` splits the measured end-to-end
latency into camera, pipeline, GUI/state machine and sound terms. The timestamp-quality report
exists for each rig camera.

---

## Branch `audio/streaming-engine` (parallel, from `main`)

**Goal:** one persistent audio stream that plays triggered sounds and steered sounds with low,
measured latency. It is independent of the video work.

- **`LatestValue`** (`phonotaxis/latest.py`, shared later by every async-latest connection):
  - holds an immutable `(seq, frame_id, t_capture_ns, value)` tuple;
  - writing it replaces one reference, and reading it reads one, so no lock is needed;
  - `read()` also returns the value's age.
- **`StreamingSoundPlayer`** (`soundmodule.py`):
  - Opens one `sd.OutputStream` at session start. If PortAudio can't drive the rig's
    high-sample-rate `hw:` device, it falls back to an ALSA PCM that stays open.
  - The block size is configurable; start at 256 samples.
  - **Each audio block:**
    1. Read the steering `LatestValue` and ramp the parameters across the block. Hold the last
       value when it is stale, and silence it after a configurable maximum age.
    2. Mix sounds triggered through `trigger(sound_id)`: a thread-safe queue of preloaded
       waveforms (no stream per sound).
    3. Append `(block, outputBufferDacTime, frame_id used, triggers started)` to a bounded ring.
  - **The callback stays minimal:** NumPy slices and multiply-adds only; no allocation and no
    printing. Underruns are counted.
  - **API:** the same public API as `SoundPlayer` (`set_sound`, `play`, `stop`,
    `connect_state_machine`, `close`), so a paradigm switches by changing one line.
  - **Synthesis:** a steered-sound generator interface (for example azimuth/gain/frequency →
    block of samples), with one built-in: an amplitude-panned tone or noise.
- **Measure:** `play()` → DAC onset for the old players and the new engine, at block sizes of
  64, 128 and 256 samples, using `devel_latency_test.py`.

**Tests (fake stream):** ramping without discontinuities, holding a stale value, timing out a
stale value, mixing triggers, and the DAC-time ring. The real-device test is skipped when no
audio device is present.

---

## Branch 2: `video/2-main-chain`: modules, connections, main chain, frame log, replay

**Goal:** the core model from the recommendation:
- modules and the async connection types;
- one main chain per camera, with a time budget;
- alignment logged at every merge;
- a bounded frame log;
- deterministic replay.

Only the tracker is moved into the main chain here. Branch 3 adds the rest.

### 2.1 Core types: new Qt-free module `phonotaxis/pipeline.py`

```python
@dataclass(slots=True)
class Frame:                       # from capture; replaces WorkerResult for frames
    frame_id: int
    image: np.ndarray
    t_capture_ns: int
    t_capture_source: int          # CAMERA / HOST / FILE / SIDECAR
    t_arrival_ns: int
    wall_time: float
    camera_frame_id: int | None = None

class Module(Protocol):
    name: str
    def step(self, x): ...                     # one input -> one output (or None)
    def step_batch(self, xs) -> list: ...      # optional; default calls step per item
    def update(self, **params): ...            # optional; applied at a frame/batch boundary
    def log_fields(self, out) -> dict: ...     # optional scalars for the frame log
    def start(self): ...                       # optional
    def stop(self): ...                        # optional
```

Every output carries the `frame_id` and `t_capture_ns` of the frame it came from, so time
always means capture time.

### 2.2 The connections
- **`Inline`:** a plain call inside the `MainChain` loop. Its timing is stamped for each step.
- **`AsyncLatest(module, source)`:**
  - own thread;
  - takes the newest input and counts the items it skips;
  - writes its output to a `LatestValue`.

  A consumer reads it with `read_latest()`, which returns the value with its source `frame_id`
  and age. Later, `ProcessWorker(latest_only=True)` becomes a thin wrapper around it.
- **`AsyncLossless(module, source, capacity)`:**
  - own thread, with a queue that never drops;
  - runs `step_batch` on everything that is waiting;
  - reports lag (now − `t_capture` of the last item processed) and backlog;
  - when the queue reaches capacity, the error is counted, logged and shown in the GUI. The
    producer is never blocked.
- **`ForkJoin`:** only the builder signature (`chain.add_parallel([...])`). It raises
  `NotImplementedError` until a measurement justifies building it (rule 5 of the
  recommendation).
- **Merging:** an inline module that reads an async value goes through
  `chain.read_latest(name)`, which records `(name, source frame_id, age)` in the current frame's
  log row. During replay, `read_latest` returns the value recorded at that point instead.

### 2.3 `MainChain`
- **Runs on one thread.**
  - Takes the newest frame from capture, with skipped frames counted.
  - Runs the inline modules in order, stamping each step's time.
  - Hands the outputs to the sinks.
- **Budget:** 70% of the frame interval by default. The chain tracks a running p99 and warns
  when it is over.
- **Errors:** an exception in a module is recorded on that frame's row; the remaining steps are
  skipped for that frame and the chain continues. `fail_fast=True` (stop instead) is for tests.
- **Parameter changes** (`chain.update(module, **params)`) are queued and applied between
  frames. The row of the frame from which a change applies records it.
- **Builder:**
  - `pipeline.main_chain(camera).add(module)`;
  - `pipeline.add_async_latest(module, source=...)`;
  - `pipeline.add_async_lossless(module, source=...)`.

  At start-up the builder checks the graph's shape: no cycles, one clock per main chain, and
  fork-join only inside the main chain. It also calls `sys.setswitchinterval(0.0005)`.

### 2.4 Sinks
- **`DisplaySink`:**
  - keeps the latest output, with no queue;
  - a Qt timer (60 Hz by default) pulls it and emits `frame_processed` with the same signature
    as today.

  This ends the unbounded build-up in the Qt queue.
- **`FrameLog`:**
  - an async-lossless writer thread that takes one compact row per frame, about 100 B;
  - each row holds `frame_id`, the clocks, `t_capture_source`, the time of each step, the
    `log_fields`, merge alignment, the lag and backlog of async connections, drop counters and
    errors;
  - rows go into growable column arrays and are flushed to an `.h5` file next to the session
    file.
- **`RecordWorker`** stays a lossless consumer of capture, on its own thread.

### 2.5 `VideoThread` becomes a coordinator (`videomodule.py`)
- It owns capture, the `MainChain` with a `Tracker` module (`ContourTracker` adapted to
  `Module`), the recorder, the display sink and the frame log.
- Its public methods forward to `chain.update`.
- `add_process_worker` keeps working: it attaches the worker as `AsyncLatest` on the tracker's
  output.
- `append_to_file` builds `/videoTracking` from the frame log's columns.
- Remove the per-frame histories that grow without limit: `capture_log`, `timing_history`,
  `data_history` and the `timestamps`/`points` lists. This also removes the coordinator's
  draining of every worker (issue 6 of the review).

### 2.6 Replay
- `ReplaySource(video, sidecar)` gives the original `frame_id`s and clocks
  (`t_capture_source = SIDECAR`). A video without a sidecar falls back to `FILE`.
- **Replay mode:**
  - processes every frame, without latest-only skipping;
  - optionally reads the latest-value pairings from a previous frame log.
- New `devel/replay_session.py <video> [--log previous.h5]`: runs headless and writes a frame
  log.

### 2.7 Companion branch in `ptparadigms`
- `LocomotionProcessor` and `ClickbaitProcessor` attach through `add_process_worker`
  (`AsyncLatest`), unchanged, so they keep working. They move to the new modules in branch 3.

**Tests:**
- Connection semantics:
  - an inline step sees every processed frame;
  - async-latest never blocks the chain and records the correct source `frame_id` and age;
  - async-lossless processes every item in order, in batches of varying size, and reports
    queue overflow as an error.
- Main chain:
  - steps run in order and each has a timing;
  - an exception affects only its own frame;
  - updates apply at frame boundaries;
  - a slow inline module triggers the budget warning and counted skips.
- **Isolation:** an async-lossless module that sleeps 20 ms, or runs a 20 ms NumPy
  computation, doesn't change the main chain's timing.
- **Replay:**
  - two replays give identical logs;
  - replaying with recorded pairings reproduces a "live" run;
  - replay works with a `HOST` sidecar, a `CAMERA` sidecar, and no sidecar.
- **Memory:** the growth in RSS over 100k synthetic frames stays bounded.
- `example_load_video_tracking.py` still loads `/videoTracking`.
- All existing tests pass. Tests of removed internals are migrated, not deleted.

**Done when:**
- The 210 fps benchmark shows no drop in throughput.
- Capture → tracker output is at or below branch 1's baseline.
- `--gui-load` no longer affects the main chain's timing.
- The locomotion and clickbait paradigms run unchanged.

---

## Branch 3: `video/3-observation-task`: Observation, framework modules, task logic, recorders

**Goal:**
- shared kinematics;
- built-in detectors;
- paradigm task logic on an async-lossless connection;
- the 30 fps and crop recorders.

Edge events are still delivered through the GUI thread in this branch (one queued Qt signal
per event, which is rare). Branch 4 replaces that delivery.

### 3.1 Data types (`pipeline.py`)
- **`Observation`:**
  - `frame_id`, `t_capture_ns`, `t_capture_source`;
  - centroid, heading, `v`, `ω`, area;
  - a `valid` flag;
  - later: `pose`, `pose_frame_id`, `pose_age`.
- **`Event(name, frame_id, t_capture_ns)`.**
- **`TaskOutput(events, control, vars)`.**

### 3.2 Framework modules (inline in the main chain)
- **`Kinematics`:**
  - extracted from `_compute_kinematics_core` in `ptparadigms/locomotion_processor.py`, without
    the contingency and points logic, and moved into `phonotaxis`;
  - keeps `@njit(nogil=True)`;
  - `dt_mode='timestamp' | 'nominal'` (see 1.3);
  - outputs an `Observation`.
  - **Unit tests:** `dt` from `t_capture` with a constant frame rate, a jittered `HOST` frame
    rate and a dropped frame. These are the tests that would have caught the 7× `dt` bug.
- **`ZoneDetector`:**
  - the zone geometry and edge logic from `VideoInterface`, plus a minimum dwell time;
  - emits `{zone}in` and `{zone}out` events with the frame's capture time;
  - `VideoInterface` keeps its API and configures it.
- **`ThresholdDetector`:** speed, heading or `ω` thresholds, with hysteresis and a minimum
  dwell time. Configured, not coded.
- **`ControlMapper`:**
  - maps one `Observation` variable to sound parameters (linear, lookup table, clipping);
  - its target point is set by command;
  - it writes to a `LatestValue`. Branch 4 connects that to the sound engine.

### 3.3 Task logic (paradigm modules, async lossless by default)
- **`TaskLogic` base class:**
  - `step(obs) -> TaskOutput`, plus a default `step_batch`;
  - `declare_events()` (used to build the `StateMatrix` inputs);
  - `command(name, **kw)` (applied between batches, with the `frame_id` at which it takes
    effect recorded).
  - It uses only `t_capture`, never the wall clock.
- **Connection:** `pipeline.add_task(task)` connects it async lossless, after the main chain's
  `Observation`. Its outputs go to:
  - events → the event sink (Qt signal in this branch);
  - `vars` → the frame log, keyed by `frame_id`;
  - the latest `TaskOutput` → the display snapshot.
- **Companion branch in `ptparadigms`:**
  - `LocomotionTask`: points growth and shrink, and the goal edge. The velocity/`ω`
    contingency becomes a configured `ThresholdDetector`.
  - `ClickbaitTask`: grid, target queue, and the target-hit edge with dwell time, written in
    NumPy (or Numba with `nogil=True`).
  - Delete `locomotion_processor.py`'s duplicate kinematics, the latches in the GUI thread
    (`goal_notified`, `target_hit_notified`) and the polling with `get_latest_state()`.

### 3.4 Recorders (fix the `clickbait_loco_timeout.py` wiring)
- `RecordWorker` gains optional `select(frame) -> bool` and `transform(frame) -> image`.
- **30 fps copy:** `select = frame_id % k == 0`, using `frame_id` so that drops don't shift
  which frames are selected.
- **210 fps crop:**
  - `transform` crops around `crop_center`, read from the tracker's `LatestValue`;
  - the crop always uses the raw grayscale image, not the binary display image;
  - the sidecar records the crop box and the source `frame_id` of the `crop_center` used.
- Replace `DownsampleStrategy` and `CropStrategy` in `ptparadigms` with these.

**Tests:**
- `TaskLogic` on synthetic `Observation` sequences:
  - edges in a single frame and edges after a dwell time;
  - hysteresis;
  - points calculated with `t_capture`;
  - reset commands.
- The same sequence in different batch sizes, or connected inline instead, gives identical
  outputs.
- The detectors catch a zone visit that lasts one frame.
- The 30 fps selection stays aligned after induced drops.
- The crop recorder writes every frame, and its sidecar contains the crop box.
- **Equivalence:** on the same recorded video, the refactored locomotion and clickbait
  paradigms give the same events as today, except for edges that today's code missed. Each
  difference is listed and explained.

**Done when:** both paradigms run on the shared modules, with no kinematics or task logic left
in the GUI thread.

---

## Branch 4: `video/4-outputs`: events and control that bypass the GUI

**Goal:** events go from the main chain or task logic to the state machine without going
through the GUI thread. Steering parameters go from the main chain to the audio callback. Both
are stamped with the frame's capture time.

### 4.1 Event timestamps (small; do first)
- `StateMachine.process_input(event, source_time=None)`.
- The controller adds a parallel `source_timestamps` array, saved by `savedata.py`, next to
  `timestamps`, which keeps its current meaning. It also saves `t_capture_source` per event.
- **Clocks:** `source_time` is `t_capture_ns` (perf_counter). `savedata` also stores a
  conversion to `time.time()` (one perf_counter ↔ time.time pair at session start) so both
  clocks can be compared.

### 4.2 State machine on a control thread
- Add a `ControlThread(QThread)`. Move the `StateMachine` and its `QTimer`s there, creating
  the timers after the move.
- `post_event(event, source_time)` is thread-safe. It emits an internal signal that is queued
  to the control thread. `EventSink` calls it.
- **Thread-affinity audit:** make every connection explicit.
  - **Controller logging:** queued to the GUI thread.
  - **Arduino output writes:** serial access from the control thread. Check whether the GUI
    also writes to it, and add a lock if it does.
  - **`integerOutput`:** direct connection to `StreamingSoundPlayer.trigger`.
  - **Controller → state machine** (`set_state_matrix`, `start`, `stop`, `force_state`,
    pause/resume): `BlockingQueuedConnection`, or a command queue.
- `threaded=False` (the default for headless runs and tests) keeps today's behaviour.
- **Decision gate:** if branch 1 shows that delivery through the GUI thread adds less than
  about 1 ms at p99 under GUI load, ship 4.1, 4.3 and 4.4 first and leave 4.2 behind a flag.

### 4.3 Connect the outputs
- **`EventSink`** calls `post_event` for events from the detectors (main chain) and from task
  logic. This replaces branch 3's Qt signal.
- **`ControlMapper`** (and task logic, when the mapping needs the paradigm's state) writes the
  steering `LatestValue` that `StreamingSoundPlayer` reads.
- **The state machine's output codes** switch the steered sound on and off.
- **Logging:** the per-block DAC log joins with the frame log on `frame_id`, which gives the
  capture → DAC latency for every block.

### 4.4 Companion branch in `ptparadigms`
- Paradigms switch to `StreamingSoundPlayer`.
- Paradigm code that calls `process_input` directly switches to `post_event`.
- The locomotion paradigm's point-tick sounds are preloaded, or synthesized in the engine,
  instead of being built in the GUI thread.

**Tests:**
- `post_event` from 8 threads while state timers are firing: no lost or duplicated events, in
  a consistent order.
- A full controller session runs with the state machine on its thread (pytest-qt).
- `source_timestamps` and `t_capture_source` are saved and loaded.
- End to end with a fake stream: a detector edge → state machine → trigger, and a steering
  value → callback, with the `frame_id` used recorded.

**Done when:**
- The LED test shows a lower median and p99 than in branch 1, with and without `--gui-load`,
  for both a zone-triggered tone and a steered sound.
- The DAC log agrees with the oscilloscope to within one audio block.
- This holds on one camera with hardware timestamps and on one without.

---

## Later (step 4 of the review): SLEAP

This is not part of these branches. Branches 2–3 prepare for it:
- `AsyncLatest` can wrap a module that runs in a separate process (frames in shared memory,
  the newest frame or a crop around `crop_center`).
- `Observation` already has the pose fields.
- A `PoseMerge` inline module reads poses with `read_latest`.
- Task logic receives every pose through an async-lossless connection.

The main measurement is the pose's age at the time it is used, and the frame log already
records it.

## Risks

- **The state machine on its own thread (4.2)** affects the controller, Arduino, the emulator
  and paradigms. The `threaded` flag and the decision gate keep this contained.
- **Hardware timestamps vary by camera:**
  - whether they mark the start or end of exposure;
  - whether the image's own metadata (U3V leader) is filled in or chunk data is needed;
  - how Aravis and Spinnaker each report them on the same Blackfly S.

  The run-time validation (1.3) and `t_capture_source` mean a wrong assumption reduces
  accuracy without breaking anything. The LED test calibrates each camera.
- **`HOST` jitter** may limit the precision of kinematics on cameras without hardware
  timestamps. The quality report in 1.6 measures it, and the smoothing in 1.3 is the remedy.
  `dt_mode='nominal'` is not a remedy for cameras whose frame interval fluctuates, as the FLIR
  cameras' does.
- **The ALSA high-sample-rate path:** it isn't yet known whether a PortAudio callback can drive
  the rig's `hw:` device at small block sizes. The audio branch measures this first.
- **Clocks:** pipeline times use `perf_counter_ns`, and saved session times stay on
  `time.time()`. Every new saved field documents its clock and its `t_capture_source`.
