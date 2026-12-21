# Video pipeline refactor: review check and implementation plan

This plan responds to `video_architecture_review.md` (repo root). Part 1 checks each claim in
that review against the code on `main` (commit `eaf88aa` plus the uncommitted recorder work).
Parts 2–4 give an implementation plan for steps 1–3 of the review's "Suggested order", one
branch per step.

---

## Part 1 — Is the review right?

The review is accurate, and I agree with its overall direction. I found two places where it
understates the work, and a few points to add.

### The seven issues

| # | Claim | Verdict | Evidence in the code |
|---|---|---|---|
| 1 | Latency is underestimated | **Confirmed** | `CaptureWorker.run` stamps `time.time()` *after* `video_source.read()` returns (`videoworkers.py:122-123`), so camera exposure, readout and transfer are not counted. `benchmark_videothread.py:193-195` stops the clock in the `frame_processed` slot. The state machine and sound output are never measured. `time.time()` is also a wall clock that NTP can adjust. |
| 2 | Too many thread hops, ending in the GUI thread | **Confirmed** | Zone event path: capture thread → `ResultRingBuffer` → contour thread → `SharedBuffer` → `VideoThread` drain loop → queued Qt signal → GUI thread → `VideoInterface.on_frame_processed` → `StateMachine.process_input`. That is 4 threads and 3 buffers. |
| 3 | One thread per module | **Confirmed** | The locomotion paradigm (`ptparadigms/locomotion_action_space.py:403`) runs kinematics as a second `ProcessWorker` that subscribes to `contour_tracker`. Because the stages run in sequence, the extra thread adds a hop but no parallelism. |
| 4 | No frame IDs, ad-hoc results | **Confirmed** | Results are keyed by float timestamp (`timing_history[timestamp]`). `_on_loco_state` runs on contour frame *N* but reads `processor.get_latest_state()`, which belongs to whichever frame the locomotion thread finished last. Contour and kinematics results are never matched to the same frame. |
| 5 | Memory grows without limit | **Confirmed** | `capture_log`, `timing_history` and `data_history` (per worker) and `VideoThread.timestamps/points` all grow every frame. Rough estimate (tracemalloc, same structures): **~1.5 kB/frame ≈ 1.2 GB/hour at 210 fps**. Some of this data is the session record that must be saved, so the fix is compact arrays streamed to disk, not just a cap. |
| 6 | Recorder can silently drop frames | **Confirmed** | The recorder's subscription is a 128-slot drop-oldest ring (`ResultRingBuffer.put_nowait`), about 0.6 s at 210 fps, and drops are not counted. The uncommitted work on `main` fixes session boundaries and encoder fallback, but drops are still silent. |
| 7 | No path for continuous control | **Confirmed, and larger than stated** | See "Corrections" below: there is no persistent audio stream for a control value to feed into. |

### Corrections and additions

1. **The state machine cannot simply be called from the pipeline thread.** The review
   proposes sending discrete events to the state machine "bypassing the GUI thread".
   `StateMachine` is a `QObject` that lives on the GUI thread, uses `QTimer`s for state and
   extra timers, and emits signals that drive the Arduino, the sound player and the
   controller's event log. `process_input` has no lock, so calling it from another thread
   would race with the timer callbacks. To bypass the GUI thread, the state machine must move
   to its own thread with its own event loop. This is the riskiest change in the plan (see
   branch 3).

2. **The sound path is probably the largest unmeasured latency, for discrete events too.**
   `SoundPlayer.play` calls `sd.play()`, which opens a new PortAudio stream for every sound.
   `AlsaPlayer.play` opens the PCM device and starts a new thread for every sound. Both add
   setup time to every trigger, which is typically far more than the 1.6–3 ms the video
   pipeline currently measures. The locomotion paradigm also builds a new `Sound` object on
   the GUI thread for every point tick (`on_point_scored`). The review's "sound engine that
   reads a value on every audio block" does not exist yet, so branch 3 has to build it. The
   same engine also fixes discrete-sound latency.

3. **GUI stalls cause more than delay.** `VideoThread` emits one queued signal per result.
   Qt's queue is unbounded, so during a GUI stall signals pile up, each holding a full frame
   (about 1.5 MB at 1440×1080), and then arrive in a burst. Zone crossings are also detected
   only on results that reach the GUI. Because `SharedBuffer(capacity=1)` overwrites, a short
   zone visit can be missed entirely.

4. **Hardware timestamps are only available for some sources.** Aravis buffers provide
   `get_timestamp()` (camera clock), `get_system_timestamp()` (host clock) and
   `get_frame_id()`. PySpin images provide `GetTimeStamp()` and `GetFrameID()`. Both sources
   live in `ptparadigms/custom_videosources.py`. `CV2VideoSource` has no hardware timestamp.
   The camera clock differs from the host clock, so an offset must be estimated, and the
   remaining fixed offset can only be calibrated with the LED test.

5. **Today's pipeline overhead is small.** By the existing benchmark it is about 3 ms mean and
   7.7 ms p99 with the locomotion paradigm. Against a ~20 ms budget, the hops matter mostly
   for the tail and for GUI stalls. This is why step 1 (measure first) is the right first
   step, and why the measurement must include the sound output.

6. **Points I agree with as written:** keep the stages Qt-free, run stages synchronously,
   use one packet type per frame, add async workers only where measurements show a need, plan
   for a separate process once SLEAP is added, and crop around the centroid for SLEAP. The
   comparison to Bonsai is fair: Rx operators run on the source's thread unless told otherwise.

---

## Part 2 — Branching

**Prerequisite:** commit the uncommitted recorder work currently on `main`
(`videoworkers.py`, `docs/video_pipeline_guide.md`, `devel/benchmark_videothread.py`,
`tests/test_recordworker.py`). All three branches depend on it. The baseline before any change
is 216 tests passing (`QT_QPA_PLATFORM=offscreen pytest tests/`, with `pytest-qt`).

Each branch depends on the one before it, so they are stacked:

```
main ── video/1-timing ── video/2-stage-pipeline ── video/3-fast-outputs
```

- Open one PR per branch and merge in order. If `main` changes, rebase 2 onto 1 and 3 onto 2.
- Branches 2 and 3 change APIs that `ptparadigms` uses. Each needs a companion branch with
  the same name in `ptparadigms` (locomotion paradigm, `custom_videosources.py`).
- Each branch must keep the paradigm-facing API working: `VideoThread`, `VideoInterface`,
  `frame_processed`, `add_process_worker`, `append_to_file`. That way `examples/` and the
  existing paradigms run on every intermediate branch.

---

## Part 3 — Branch plans

### Branch 1: `video/1-timing` — timestamps, frame IDs, end-to-end latency

**Goal:** know where the time goes, from photon to sound, before changing the architecture.
This branch only adds instrumentation and does not change the threading.

#### 1.1 Clock convention — new `phonotaxis/timing.py`
- `now_ns() = time.perf_counter_ns()` (monotonic) for all latency measurement.
- Keep `time.time()` for the timestamps that are already saved (controller events,
  `/videoTracking`), so existing data files keep the same meaning. New code records both
  clocks where it needs to.

#### 1.2 Richer frames from `VideoSource` — `videosource.py`
- Add a `FrameInfo` dataclass with fields `ok`, `image`, `t_arrival_ns` (host, when `read`
  returned), `hw_timestamp_ns` (camera clock or `None`), `camera_frame_id` (or `None`) and
  `source_index` (frame index in a file).
- Add `VideoSource.read_frame() -> FrameInfo`. The default implementation wraps `read()`, so
  existing sources keep working unchanged. `CV2VideoSource` fills `source_index` from
  `CAP_PROP_POS_FRAMES` for files.
- In `ptparadigms` (companion branch), override `read_frame` in `AravisVideoSource` (buffer
  timestamp, system timestamp, frame id) and `PySpinVideoSource` (`GetTimeStamp`,
  `GetFrameID`). Check the camera documentation for whether the timestamp marks exposure
  start or end, and record which in a docstring.

#### 1.3 Camera clock to host clock — `timing.py`
- Add `ClockMapper`, which estimates `offset = t_arrival − hw_timestamp` as the minimum over a
  sliding window of about 2 s (the frame with the least transfer delay). It also tracks drift.
- The mapped capture time `t_capture_ns = hw_timestamp + offset` then has a fixed bias equal
  to the minimum transfer time. Calibrate that bias once per rig with the LED test (1.6) and
  store it in `config.py` as `CAMERA_LATENCY_OFFSET_MS`.
- Sources without hardware timestamps fall back to `t_arrival_ns` minus that config offset.

#### 1.4 Frame IDs through the existing pipeline — `resultbus.py`, `videoworkers.py`
- Give `WorkerResult` an optional `frame_id: Optional[int] = None` field and a `meta` dict for
  the clock fields. Defaults keep all existing constructors valid.
- `CaptureWorker` and `FileCaptureWorker` assign a monotonically increasing `frame_id` and
  copy `FrameInfo` into `meta`. `ProcessWorker` copies `frame_id` and `meta` to its output.
- Count camera-level drops from gaps in `camera_frame_id`, and pipeline drops in
  `ResultRingBuffer` (add a `dropped` counter in `put_nowait` when it overwrites).

#### 1.5 Make recorder drops visible — `videoworkers.py`
- `RecordWorker` counts dropped frames (gaps in `frame_id` between consecutive written
  frames) and prints a warning when a recording ends with drops.
- It writes a sidecar file `<video>.frames.csv` with columns `frame_id`, `camera_frame_id`,
  `t_capture_ns`, `t_arrival_ns` and `wall_time`, one row per written frame. This file is also
  the input for replay in branch 2.
- Raise the default queue size, or set it from fps (for example 2 s of frames), and document
  the memory cost.

#### 1.6 Measure end to end
- **Software probes.** Add optional `now_ns()` stamps at: frame arrival, stage start and end
  (already in `ProcessWorker`), signal emit in `VideoThread`, slot entry in `VideoInterface`,
  entry to `StateMachine.process_input`, and entry to `SoundPlayer.play`/`AlsaPlayer.play`.
  Collect them in a small in-memory ring keyed by `frame_id`, dumped at the end of the run.
  Do not add per-frame dicts that grow without limit.
- **Benchmark.** Extend `devel/benchmark_videothread.py` to report a per-hop breakdown:
  capture→stage, stage, stage→emit, emit→slot, slot→state machine, state machine→sound call.
  Report mean, p95, p99 and max. Add a `--gui-load` option that blocks the GUI thread for
  N ms at random intervals, to show the tail effect from correction 3.
- **Hardware test, new `devel/devel_e2e_latency.py`.** An Arduino output drives an LED in the
  camera's view. A one-stage brightness-ROI detector triggers a zone-style event, the state
  machine plays a tone, and an oscilloscope captures the LED drive pin and the sound card
  output, as in the existing `devel_latency_test.py`. Optionally, feed both signals into a
  2-channel line-in for automatic analysis. Run about 200 trials at random intervals and
  record the onset-to-onset latency distribution. Run it with **both** `SoundPlayer` and
  `AlsaPlayer`, at 210 fps.
- **Sound path alone.** Measure `play()` call → DAC onset with no video, for both players,
  using `devel_latency_test.py`. Repeat with a persistent `sd.OutputStream` at small block
  sizes. This tells branch 3 how much the streaming engine will gain.

**Tests:** frame IDs are monotonic and propagate through two chained `ProcessWorker`s.
`ClockMapper` recovers a known offset and drift from synthetic data with jitter. Drop counters
match induced overflows. The recorder sidecar has one row per written frame and its gaps match
the drop count.
**Done when:** a written latency budget table (in `docs/video_pipeline_guide.md`) splits the
measured end-to-end distribution into camera, pipeline, GUI/state-machine and sound terms.
That table decides the priorities inside branches 2 and 3.

---

### Branch 2: `video/2-stage-pipeline` — synchronous stages, packet, logging, replay

**Goal:** one real-time thread runs an ordered list of stages on each frame. Results are tied
to `frame_id`, timing is recorded automatically, memory is bounded, and recorded video can be
replayed deterministically.

#### 2.1 New Qt-free module `phonotaxis/pipeline.py`

```python
@dataclass(slots=True)
class FramePacket:
    frame_id: int
    image: np.ndarray
    t_capture_ns: int          # host-clock estimate of exposure (branch 1)
    t_arrival_ns: int
    wall_time: float           # time.time(), for saved data
    camera_frame_id: int | None = None
    results: dict[str, Any] = field(default_factory=dict)          # stage name -> result
    timings: dict[str, tuple[int, int]] = field(default_factory=dict)  # stage -> (start, end)
    error: str | None = None

class Stage(Protocol):
    name: str
    def process(self, packet: FramePacket) -> Any: ...    # return value stored in results[name]
    def log_fields(self, result) -> dict[str, float]: ... # optional scalars for the frame log
    def start(self) -> None: ...                          # optional
    def stop(self) -> None: ...                           # optional
```

- Each stage returns a small dataclass, for example `ContourResult(centroid, orientation,
  area, contour, binary)`, instead of free-form dict keys. Downstream stages read
  `packet.results['contour']`.
- `Pipeline(stages, sinks)` runs on one thread. It takes the newest captured frame (latest-only
  live, every frame in replay), runs the stages in order, stamps `timings`, then hands the
  packet to the sinks. If a stage raises an exception, the error is recorded on the packet with
  its `frame_id`, the remaining stages are skipped for that frame, and the pipeline continues.
  A `fail_fast` flag makes it stop instead, for tests.
- Parameter changes from the GUI (threshold, mask, zones) are queued and applied at the next
  frame boundary through `pipeline.update(stage_name, **params)`. This way a stage never sees
  a half-updated mask.
- `FunctionStage(name, fn)` adapts the existing strategy callables, which take a
  `WorkerResult`, so `ContourTracker` and `LocomotionProcessor.__call__` work before they are
  converted.

#### 2.2 Stages and sinks
- `ContourStage`: wraps `ContourTracker`, producing a `ContourResult`.
- `ZoneStage`: moves zone detection out of the GUI. It owns the zone geometry, compares
  against the previous frame, and returns the edges (`[('IZin', idx), ...]`) for every frame.
  This removes the "missed short zone visit" problem regardless of display rate. In this
  branch, each edge is delivered to the state machine through **one queued Qt signal per edge**
  (rare, small payload), not per frame. Branch 3 replaces this delivery path.
- `DisplaySink`: keeps only the latest packet (a lock-protected reference, no queue). The GUI
  pulls it with a `QTimer` at a fixed rate (default 60 Hz) and emits `frame_processed` with the
  same signature as today. The GUI therefore can no longer build up a backlog.
- `FrameLogSink`: puts a compact row per frame into a bounded queue drained by a writer thread.
  The row holds `frame_id`, the clocks, per-stage durations, `log_fields()` scalars, the error
  flag, and the drop counters. Rows go to chunked, growable NumPy column arrays (about 100 B
  per frame), flushed to an `.h5` file next to the session file. If the queue overflows, the
  sink counts the overflow and never blocks the pipeline.
- `RecordWorker` stays on its own thread and keeps subscribing to capture. It needs every
  frame, not the latest one, and must not hold up the pipeline.

#### 2.3 `VideoThread` becomes a thin coordinator (`videomodule.py`)
- Owns the capture worker, `Pipeline` (thread), `RecordWorker` (thread) and `DisplaySink`
  timer. It keeps its public methods (`set_threshold`, masks, `mode`, `start/stop_recording`,
  `append_to_file`, `paused`). Those methods now forward to `pipeline.update`.
- `add_process_worker` stays for *asynchronous* side analyses, as the review recommends, now
  subscribing to a `packets` topic on the bus. A new `add_stage(stage, after=None)` is the
  normal way to extend the pipeline.
- `append_to_file` writes `/videoTracking` with the same datasets as today, built from the
  frame log's columns. Delete `timestamps`/`points` lists, `capture_log`, `timing_history` and
  `data_history`. If keeping them for one release eases migration, make them bounded views of
  the log.
- `VideoInterface` keeps its API (`zones`, `add_zone`, `get_events`,
  `connect_state_machine`). Internally it configures `ZoneStage` and connects its edge signal
  to the state machine.

#### 2.4 Replay
- `ReplaySource(video_path, sidecar_csv)` yields `FrameInfo` with the original `frame_id` and
  clocks from the branch 1 sidecar.
- `Pipeline(..., mode='replay')` processes every frame (no latest-only dropping) as fast as
  possible or at real time. It produces a frame log whose results match the live session's
  results for deterministic stages.
- New `devel/replay_session.py <video> [--stages ...]`. It runs headless and writes the frame
  log, for offline debugging and regression checks.

#### 2.5 Companion branch in `ptparadigms`
- Convert `LocomotionProcessor` into a `LocomotionStage` that reads
  `packet.results['contour']`. Drop its thread, `_state_lock` and `get_latest_state` polling.
  `_on_loco_state` reads `packet.results['locomotion']` of the displayed packet, so the plot
  and contour come from the same frame.
- Point ticks and goal detection should come from stage outputs, not from the display-rate
  callback. Until branch 3 they use the same per-edge queued signal as zones.

**Tests:**
- Pipeline unit tests: stage order, timing stamped per stage, exception isolation, parameter
  updates applied at frame boundaries.
- `ZoneStage` catches a one-frame zone visit that a 60 Hz display would miss.
- Replay determinism: replaying the same file twice gives identical logs, and a synthetic
  "live" run equals its replay.
- Memory: RSS growth over 100k synthetic frames stays below a fixed bound.
- `/videoTracking` HDF5 output stays compatible (`example_load_video_tracking.py` still loads
  it).
- All existing tests pass. Tests of removed internals are migrated, not deleted.

**Done when:** the benchmark at 210 fps (synthetic and the real rodent video) shows no
throughput regression and lower capture→zone-event latency than branch 1's baseline, and the
`--gui-load` tail no longer delays zone events. The locomotion paradigm runs unchanged from the
user's point of view.

---

### Branch 3: `video/3-fast-outputs` — events and continuous control that bypass the GUI

**Goal:** discrete events reach the state machine, and continuous values reach the sound
output, without going through the GUI thread. Events are stamped with the frame's capture time.

#### 3.1 Event timestamps (small, do first)
- Change the signature to `StateMachine.process_input(event, source_time=None)`. Its
  `_process_event` already accepts a timestamp.
- **Do not silently change the meaning of saved times.** The controller keeps logging the
  processing time in `timestamps` and adds a parallel `source_timestamps` array (capture time
  for video events, NaN otherwise), saved by `savedata.py`. State timers still start at
  processing time.

#### 3.2 State machine on its own thread
- Add a `ControlThread(QThread)` with its own event loop. Move the `StateMachine` (and its
  `QTimer`s, created after the move) there with `moveToThread`.
- Add a thread-safe entry point `StateMachine.post_event(event, source_time)`. It emits an
  internal signal that Qt queues into the control thread, so the pipeline thread never touches
  state-machine data. Queued delivery to a non-GUI thread does not wait on GUI repaints.
- **Thread-affinity audit.** Every connection to the state machine's signals must be checked
  and made explicit:
  - `SessionController._on_event_processed` / `_on_state_changed`: these modify lists the GUI
    reads. Use a queued connection to the controller on the GUI thread (logging may lag; the
    state machine does not wait for it).
  - `ArduinoInterface._on_output_changed`: a direct connection that writes serial from the
    control thread. Check that the pyfirmata2 board object is not also written from the GUI
    thread, or guard it with a lock.
  - Sound triggers (`integerOutput`): direct connection to the new engine's `trigger()`
    (3.3), which only enqueues work and is safe from any thread.
  - Controller → state machine calls (`set_state_matrix`, `start`, `stop`, `force_state`,
    pause and resume in `prepare_next_trial`): send them to the control thread with
    `QMetaObject.invokeMethod(..., BlockingQueuedConnection)`, or through a small command
    queue.
- Keep a `threaded=False` option (the default for `create_gui=False` and tests) that keeps
  today's single-thread behaviour, so `test_statemachine.py`/`test_controller.py` run as before.
  Add a threaded test suite on top.
- **Decision gate:** if branch 1's numbers show that GUI-thread delivery adds less than about
  1 ms at p99 under realistic GUI load, ship 3.1 and 3.3 first and leave 3.2 behind a flag. 3.2
  carries most of this branch's risk.

#### 3.3 Streaming sound engine and continuous control — `soundmodule.py`
- `LatestValue`: a single-writer slot holding an immutable `(frame_id, t_capture_ns,
  values)` tuple. The write is one reference assignment and the read is one load, so no lock
  is needed in CPython. The pipeline's `ControlStage` (paradigm-defined, for example pose →
  azimuth or gain) writes it every frame.
- `StreamingSoundPlayer`: one persistent output stream opened at session start
  (`sd.OutputStream` callback; ALSA `hw:` device via PortAudio if it supports the 192/384 kHz
  rate, otherwise a persistent-PCM version of `AlsaPlayer`). Block size is configurable; start
  at 256 frames and tune using branch 1's measurements. On each block the callback:
  1. reads `LatestValue` and applies it with per-block ramping (no clicks), and holds the last
     value if the source is stale;
  2. mixes any sounds triggered through `trigger(sound_id)`, a lock-free queue of preloaded
     waveforms, which replaces opening a stream per sound;
  3. records `(block index, outputBufferDacTime, frame_id applied, trigger ids started)` in a
     bounded ring. Joined with the frame log, this gives **frame-capture → DAC latency for
     every block**, which closes the measurement loop from branch 1.
- It has the same public API as `SoundPlayer` (`set_sound`, `play`, `stop`,
  `connect_state_machine`, `close`), so paradigms can switch by changing one line. Keep the old
  players.
- The callback must stay minimal (NumPy slicing and multiply-add only, no allocation, no
  printing). Log underruns (`status.output_underflow`) and expose them as a counter. If they
  appear once SLEAP is running in-process, that is a measured argument for review step 4's
  separate process.
- Locomotion paradigm (companion branch): preload tick sounds per point value, or synthesize
  the tick in the engine from a parameter, instead of building a `Sound` on the GUI thread for
  each point.

#### 3.4 Video events through the fast path
- `ZoneStage` (and locomotion goal detection) calls `state_machine.post_event(idx,
  t_capture)` directly from the pipeline thread. This replaces branch 2's per-edge Qt signal.
  The GUI still receives `eventProcessed` through its queued connection, for display only.

**Tests:**
- `post_event` from 8 threads concurrently with state timers: no lost or duplicated events,
  and the transition order is consistent with the timestamps.
- Controller session runs end to end with the state machine threaded (pytest-qt).
- `source_timestamps` are saved and loaded.
- Streaming engine with a fake stream: ramping, stale-value hold, trigger mixing, and the
  DAC-time log. Skip the real-device test when there is no audio device.

**Done when:** the hardware LED test (branch 1) shows a lower median and p99 end-to-end
latency than branch 1 for both a zone-triggered discrete sound and a pose-steered continuous
sound, with and without `--gui-load`. The per-block DAC log agrees with the oscilloscope to
within one audio block.

---

## Part 4 — Risks and open questions

- **Moving the state machine to its own thread (3.2)** affects the controller, the Arduino
  module, the emulator and every paradigm that calls `state_machine.process_input` from the
  GUI. The `threaded` flag and the decision gate keep this manageable. Paradigm code that
  calls `process_input` directly (for example `on_goal_reached`) must switch to `post_event`.
- **The ALSA high-sample-rate path:** it is not yet known whether PortAudio can drive the
  384 kHz `hw:` device with a callback at small block sizes. Branch 1's sound-path
  measurement should answer this before 3.3 picks a backend.
- **The hardware timestamp semantics** (exposure start or end, clock drift) differ between
  FLIR and other GenICam cameras. Verify them on the rig camera in branch 1.
- **Wall clock vs monotonic clock:** saved data stays on `time.time()` and latency uses
  `perf_counter_ns`. Every new saved field must document which clock it uses.
- **Out of scope here (review step 4):** SLEAP, cropping and the separate video process.
  Branch 2 keeps that option open: stages are Qt-free and the packet contains only
  picklable or shared-memory-friendly data.
