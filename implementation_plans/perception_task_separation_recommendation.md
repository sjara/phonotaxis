# How to split video processing, task logic, and state-machine events

## Context

The advisor's updated review (`phonotaxis/implementation_plans/updated_video_architecture_review.md`)
keeps the worker/bus framework and puts the outputs that bypass the GUI first. The open question
is where the boundary between video processing and task logic should go, how events for the
state machine should be produced, how much modularity is appropriate, and how this compares to
common practice in real-time systems.

### What the code does today

- `ptparadigms/locomotion_processor.py`: `_compute_kinematics_core` calculates velocity and
  heading **and** the task rule (`contingency_met`, points growth/shrink) in one Numba function.
  `LocomotionState` mixes both kinds of value.
- `ptparadigms/clickbait_processor.py`: has its own copy of the kinematics plus the task rule
  (grid, `active_target`, `target_dist`, `target_hit`) in `process_frame`.
- Edge detection ("goal reached", "target hit") is a flag that is set once in the GUI thread
  (`goal_notified`, `target_hit_notified`) when the display slot polls `get_latest_state()`.
  The flag then calls `process_input` or plays a sound.
- Zone events are a third version of the same idea, in `VideoInterface` (`phonotaxis/videomodule.py`).
- `ProcessWorker(latest_only=True)` is the only way to control timing between workers today, and
  the results of a `latest_only` worker reach other code only by polling (`get_latest_state()`).

The result: the same kinematics code exists twice, the task rules can't be tested without
video, the events depend on the GUI's timing, and which results are aligned to which frame is
not visible anywhere.

## Recommendation

### Core model: modules and connection types

The pipeline is built from **modules** joined by **connections**.

- **A module is only a computation:** `step(input) -> output`. It does not know which thread it
  runs on, and it is written the same way regardless of how it is connected.
- **The connection decides the thread and the timing alignment.** The same module can be
  connected inline, in a fork-join, or asynchronously, without changing its code. A module can
  therefore be moved out of the main chain when measurements show it is too slow, or back in
  once it has been optimized.

There are four connection types:

| Connection | Bonsai equivalent | Thread | Timing alignment | Use it for |
|---|---|---|---|---|
| **Inline** (in sequence, same thread) | Operators on one scheduler | The caller's | Strict: same frame; adds its time to the chain | Steps that depend on each other (tracker → kinematics → detectors) |
| **Fork-join** (parallel branches on the same frame; wait for all) | Branch, then `Zip` | A small worker pool | Strict: same frame (`frame_id`s must match); the chain waits for the slowest branch | Independent, heavy steps on the same frame that release the GIL |
| **Async, latest value** (own thread; the consumer reads the newest output) | `ObserveOn` + `WithLatestFrom` | Its own (or a process) | Loose: never blocks the consumer; the value may come from an older frame. Its source `frame_id` and age are recorded | Slow optional inputs (SLEAP poses), today's `latest_only`, the display, sound parameters |
| **Async, lossless** (own thread; queue that never drops, processed in batches) | `ObserveOn` + `Buffer` | Its own | Every item is processed, in order, possibly late. Lag and backlog are recorded | Paradigm task logic, recorders, the frame log, events to the state machine |

**Every merge declares and logs its alignment.** A "same frame" merge waits and checks that the
`frame_id`s match. A "latest available" merge never waits and records the source `frame_id` and
its age in the per-frame log. This makes it visible, for every frame, which streams were aligned
and by how much. Bonsai does not record this. Logging the pairing also keeps replay
deterministic: replay reuses the recorded pairing instead of whatever happened to be latest.

### Rules for the main chain

Connection types alone don't guarantee real-time behaviour, so these rules apply:

1. **One main chain per camera, driven by capture.** Each new frame triggers the main chain,
   which takes only the newest frame (stale frames are skipped and counted). It is the only part
   with a timing guarantee: a time budget per frame (default 70% of the frame interval, checked
   at p99) that the framework measures and reports.
2. **Nothing may slow the main chain except steps inside it.** Inline and fork-join steps count
   toward the budget. Async branches return to the main chain only as a latest value with its
   age, never by making it wait.
3. **Restricted shape.** Fork-join exists only inside the main chain. No cycles, and no second
   clock driving the main chain. Async branches can have their own inline steps.
4. **Ownership default.** Framework modules (tracker, built-in kinematics, built-in detectors,
   control mapper) are inline in the main chain, with known, tested cost. Paradigm modules are
   connected **async, lossless** by default. A developer who has measured their module can
   connect it inline or in a fork-join instead; the framework then warns if the budget is
   exceeded.
5. **Fork-join is implemented only when a measurement calls for it.** It saves time only for code
   that releases the GIL, and each join costs about 0.05–0.5 ms. Nothing qualifies today (tracker
   ≈ 1.2 ms; every other step takes microseconds). The API is designed so a
   `Parallel([branch_a, branch_b])` step can be added later without changing anything else.
6. **Rules for any module that runs on a thread** (any async connection, or the main chain):
   - Write per-frame math with NumPy, or with Numba functions compiled with
     **`@njit(nogil=True)`** (`ptparadigms/locomotion_processor.py` already does this). A Numba
     function without `nogil=True` holds the GIL for its whole run, and a long pure-Python loop
     can delay other threads by up to the interpreter's switch interval (5 ms by default).
   - Prefer processing a batch at once (vectorized) over a Python loop per item when the per-item
     work is more than a few operations.
   - No blocking I/O (files, network, GUI calls) inside a module. Use the outputs instead.
   - The framework sets the switch interval to 0.5 ms (`sys.setswitchinterval`) at start-up.
   - The framework enforces these rules by measurement, not trust: per-step times in the main
     chain, and lag (now − `t_capture` of the last processed item) and backlog for every async
     connection, all in the per-frame log. Warnings appear when they cross thresholds (default:
     lag > 20 ms). If a lossless queue reaches its (large) capacity, that is counted as an error
     and reported loudly, not dropped silently. A module that holds the GIL shows up as rising
     main-chain step times.
   - A module that can't follow these rules can be moved to a separate process without changing
     its interface, since `Observation`s are small and outputs already go through thread-safe
     paths.

### Default configuration

The framework sets up this configuration by default. Paradigms add their own modules to it.

```
                     ┌─[async, lossless]─► Recorder threads ──► ffmpeg processes ──► videos + sidecars
                     │     (30 fps full frame: frame_id % 7 == 0;  210 fps crop around crop_center)
                     │
 Camera ─► Capture ──┼─[async, latest]─► MAIN CHAIN thread (budget: 70% of frame interval)
           thread    │     tracker ─► kinematics ─► [pose merge] ─► detectors ─► control mapper ─► outputs
           (clock;   │     (all inline)                  ▲                                        │
           stamps    │                                   │ [async, latest]: pose + age            ├─► events ──[async, lossless]─► state machine
           frame_id, │                                   │                                        ├─► sound params ─[async, latest]─► sound engine
           camera ts)│                                   │                                        ├─► crop_center ─[async, latest]─► crop recorder
                     │                                   │                                        ├─► frame row ──[async, lossless]─► log writer
                     │                                   │                                        ├─► display ────[async, latest]─► GUI
                     │                                   │                                        └─► Observation ─[async, lossless]─► TASK LOGIC thread
                     │                                   │                                                                              (paradigm code;
                     └─[async, latest]─► SLEAP process (later) ──[async, lossless]: every pose ──────────────────────────────────────►  batch per run)
                                                                                                  task logic ─► events, sound params, task vars
```

- **Capture** only reads frames, assigns `frame_id` and the camera/host timestamps, and hands
  each frame to its consumers. It does no slow work. It already exists as `CaptureWorker`,
  which publishes on the `ResultBus`.
- **Recorders** are lossless consumers of capture, one thread per output file. They receive every
  frame regardless of how long processing takes. They can drop frames only if an encoder falls
  behind. Those drops are counted, and each sidecar file shows exactly which frames were written.
- **The main chain** holds only framework modules by default, so its cost is known (measured:
  tracker ≈ 1.2 ms, kinematics ≈ 0.01 ms per frame at 1440×1080), well inside the 4.76 ms interval
  at 210 fps. Skipped frames are still in the video and can be processed later with replay.
- **Task logic** receives every `Observation` through a lossless connection and processes
  everything that arrived since its last run as one batch. If paradigm code is slow, batches
  grow, but no sample is lost, every `dt` stays correct, and it catches up on its own.

In the earlier version of this document, the main chain was called the "fast tier" and the
lossless task-logic branch the "slow tier". Those are now just descriptions of this default
configuration, not separate parts of the architecture.

### Module list

| Module | Connection (how it is attached) | Runs on | Inputs | Outputs |
|---|---|---|---|---|
| **Capture** (`CaptureWorker`) | Source; the clock for its main chain | Capture thread | Camera via `VideoSource` (image, camera timestamp, camera frame ID) | Frame message (`frame_id`, camera and host timestamps, image) to every consumer; camera-level drop count |
| **Recorder, 30 fps full frame** (`RecordWorker` + select) | Async, lossless from capture (bounded queue; drops counted) | Own thread + ffmpeg **process** | Every frame from capture | Video file of frames with `frame_id % 7 == 0`; sidecar (`frame_id`, timestamps); drop count |
| **Recorder, 210 fps crop** (`RecordWorker` + crop transform) | Async, lossless from capture; reads `crop_center` as a latest value from the main chain | Own thread + ffmpeg **process** | Every frame from capture; latest `crop_center` | 480×480 video of every frame; sidecar (`frame_id`, timestamps, crop box); drop count |
| **Main chain runner** | Async, latest from capture (newest frame; skipped frames counted) | Main-chain thread | Newest frame; parameter changes applied at frame boundaries | Runs the inline modules below, in order, once per frame; per-step timings; budget checks |
| ↳ **Tracker** (framework) | Inline | Main chain | Frame message; parameters (threshold, mask) | Centroid, orientation, area, contour; `crop_center` |
| ↳ **Kinematics** (framework) | Inline | Main chain | Tracker result; `t_capture` | `Observation` (`frame_id`, `t_capture`, centroid, heading, v, ω, area, quality) |
| ↳ **Pose merge** (later) | Inline step that reads SLEAP's output as a latest value | Main chain | `Observation`; latest pose with its source `frame_id` and age | `Observation` with pose keypoints, their source `frame_id` and age |
| ↳ **Built-in detectors** (zones, speed/heading/ω thresholds, dwell) | Inline | Main chain | `Observation`; detector settings from the paradigm (geometry, thresholds; configured, not coded) | Named events, stamped with `t_capture` |
| ↳ **Control mapper** (built-in; for sound steering) | Inline | Main chain | `Observation`; mapping settings from the paradigm (input variable such as x, speed or distance to a point; output parameter such as azimuth, gain or frequency; linear/lookup/clipping; target point sent as a command at trial boundaries) | Sound parameters (for example `{azimuth, gain, freq}`) for every frame, tagged with `frame_id` and `t_capture` |
| ↳ **Output sinks** | Inline (each hands off to an async connection) | Main chain | Events, sound parameters, `Observation`, timings | Events → state machine (lossless); sound parameters → sound engine (latest); `crop_center` → crop recorder (latest); `Observation` → task logic (lossless); frame row → log writer (lossless); display packet → GUI (latest) |
| **Task logic** (paradigm code: custom kinematics, points, target hit, pose rules, task-dependent sound mapping) | Async, lossless from the main chain (default; may be connected inline if measured to fit the budget) | Task-logic thread | Batch of `Observation`s; every pose from SLEAP (lossless); commands from controller at trial boundaries (set target, reset points), applied between batches | Named events (stamped with the `t_capture` of the frame where the condition became true) → state machine; sound parameters when the mapping needs paradigm state → sound engine; task variables keyed by `frame_id` → log; latest task state → GUI; lag and backlog |
| **SLEAP** (later) | Async, latest from capture (newest frame, or a crop around `crop_center`) | Separate **process** (frames via shared memory) | Newest frame or crop | Pose tagged with `frame_id`: to the main chain as a latest value, and to task logic losslessly |
| **Frame log writer** | Async, lossless from the main chain and task logic (bounded; never blocks them; overflow counted) | Logger thread | Per-frame rows | Per-frame log file (IDs, timestamps, step timings, outputs, merge alignment, lag, drops), joined on `frame_id` |
| **State machine** | Async, lossless (queued events) | Control thread (branch 3; until then, the GUI thread) | Events with source timestamps; commands from controller (set matrix, start, stop) | State changes; Arduino outputs; sound triggers, including switching the steered sound on and off (output code); event log (to controller) |
| **Sound engine** (persistent stream; synthesis of the steered sound) | Reads sound parameters as a latest value; triggers arrive through a lossless queue | Audio callback thread (owned by the audio driver) | Latest sound parameters, read at the start of every audio block (held between video updates); trigger and on/off codes from the state machine; preloaded waveforms or wavetables | Audio samples to DAC, with each parameter ramped across the block (no clicks); per-block log (DAC time, `frame_id` of the parameters used) |
| **Controller + GUI** | Reads the display as a latest value (polled at ~60 Hz) | Qt main thread | Display snapshot; event log from state machine; user input | Trial commands (to state machine and task logic); parameter changes (to the main chain); saved session data |

In total: 8 threads in phonotaxis' own code (capture, 2 recorders, main chain, task logic,
logger, Qt main, and the control thread from branch 3), 1 audio callback thread, and 2–3
external processes (ffmpeg ×2, later SLEAP). A fork-join pool is added only if fork-join is used.
Each async connection exists because the two sides run at different rates, have different
owners, or one side can block.

The fastest event path (built-in detector) crosses three thread boundaries: capture → main chain
(newest frame), main chain → state machine (queued event), and state machine → audio callback
(trigger queue). An event from paradigm code crosses one more: main chain → task logic. None of
them goes through the GUI thread.

The sound-steering path follows the same layout. **Mapping** (Observation → sound parameters)
runs inline in the main chain when it depends only on the `Observation`, or in task logic when it
needs paradigm state. **Synthesis** runs only in the audio callback, which reads the newest
parameters at every block on its own clock, so audio never waits for video and video never
waits for audio. The state machine only switches the steered sound on and off; the mapper runs
all the time. Latency = main chain (≈1.2 ms) + wait for the next audio block (≤ one block) +
the sound card's output buffer, and the per-block log measures it continuously. Optionally, the
mapper can extrapolate position with the measured velocity to the expected DAC time.

### 1. Tracker and kinematics: framework modules
- They turn pixels into an `Observation` dataclass for each frame: `frame_id`, `t_capture`,
  centroid, heading, velocity, angular velocity, area, and quality/validity flags.
- They contain no task concepts (no targets, points, or rules). They live in `phonotaxis` and
  every paradigm reuses them. This removes the duplicated kinematics in
  `locomotion_processor.py` and `clickbait_processor.py`.
- Each is a separate module, so each is timed separately (the "chain of strategies" from the
  updated review).
- Kinematics uses the frame's capture time (hardware timestamp) for `dt`. That is where the ~7×
  `dt` bug belongs and where a small unit test would have caught it.

### 2. Built-in detectors and control mapper: framework modules, configured by the paradigm
- The paradigm **configures** them (zone geometry, speed/ω thresholds, minimum dwell time,
  hysteresis, sound mappings) and does not write code for them. That keeps their cost known, so
  they can stay inline in the main chain.
- They give the lowest-latency events and sound parameters, so anything where latency matters
  should be expressed with them where possible. `VideoInterface` zones become one of these
  detectors.
- Events are named and declared when the detector is configured, so the `StateMatrix` inputs can
  be built from them, like today's `{zone}in/{zone}out` convention.

### 3. Task logic: paradigm modules
- Stateful and deterministic: `step_batch(observations) -> TaskOutput(events, control, vars)`.
  The default `step_batch` calls `step(obs)` for each `Observation`, so simple paradigms only
  write `step`. It uses only `obs.t_capture` and never the wall clock, so replaying a recording
  reproduces the same events, whatever the batch sizes or connection type.
- It owns the paradigm's rules (contingency, accumulating points, target hit, pose rules) **and
  their edge detection**: rising and falling edges, hysteresis, and minimum dwell time. Latches
  move out of the GUI. "Stay in the target for 200 ms" is measured in capture time.
- It produces three things:
  - **Discrete events:** named and declared at construction, each stamped with the `t_capture`
    of the frame where the condition became true.
  - **Continuous control values:** for sound steering. Their age is logged by the sound engine.
  - **Task variables:** for the log and the plot, keyed by `frame_id`.
- It is unit-tested on synthetic or recorded `Observation` sequences, with no video, Qt, or
  hardware.

### 4. The boundary with the state machine
- **Rule of thumb:** anything evaluated every frame on continuous signals belongs in detectors or
  task logic. Anything about the order and timing of trials belongs in the state machine
  (states, timers, outputs, rewards).
- Detectors and task logic emit their events **without checking the current state**. The state
  matrix decides which events matter in which state. This is the convention of Bpod-style state
  machines, and it keeps task logic simple.
- Information flows back only through explicit commands at trial boundaries (`set_target`,
  `reset_points`, new thresholds), sent from the controller or paradigm. The main chain applies
  them at a frame boundary and async modules between batches. Record the `frame_id` from which
  each command takes effect.

### How much modularity
- **Too little** is today's situation: perception and rules are combined. That causes the
  duplication, prevents testing in isolation, and lets the GUI decide event timing.
- **Too much** is an unrestricted graph: a thread per small step, branches merging anywhere,
  several clocks. Each extra hop adds latency, and timing paths become hard to trace to a frame.
  In Python, parallel branches also don't run at once unless their code releases the GIL.
- **What this model allows:** many small modules, each timed separately, joined by four explicit
  connection types, under the main-chain rules. That keeps Bonsai's useful flexibility (choosing
  per connection whether streams are strictly aligned or loosely coupled) while keeping one
  clock and a visible alignment record.
- **When to make a connection async:** only where the code is slower than the budget allows
  (SLEAP), can block, or is paradigm code that hasn't been measured. Everything else is inline.
- **The cost:** an inline call between modules takes microseconds. An async hop takes about
  0.1–1 ms plus jitter.

### When SLEAP is added (separate process)
- SLEAP runs out of process on the newest frame (or a crop around `crop_center`) and returns
  poses tagged with their `frame_id`.
- The main chain merges the latest pose with its age (pose merge), so detectors and the control
  mapper can use it and can hold or disable output when the pose is too old. Task logic receives
  every pose losslessly.
- The rest of the main chain is unaffected: centroid, zones and other built-in detectors keep
  running on every frame.

## How this compares to existing real-time systems

| System | How it splits the work | What applies here |
|---|---|---|
| Bpod / pyBpod, Harp | A state machine on a microcontroller receives **binary, timestamped events** from separate modules (for example analog-threshold modules turn continuous signals into events). | The state machine only receives events, and a separate component converts continuous signals into events. This matches the built-in detectors and task logic (sections 2–3) and the state-machine boundary (section 4). |
| DeepLabStream, DLC-Live closed loop | pose estimation → a separate **"trigger"** module (the experiment's condition) → stimulation. DLC-Live calls its post-pose step a "Processor". | This is essentially the proposed perception and task logic split, and it is the established pattern for closed-loop pose experiments. |
| Bonsai | A dataflow graph. Operators run **synchronously on the source's thread** unless a scheduling operator is added. Branches can be joined with `Zip` (wait for all) or merged with `WithLatestFrom` (newest value). | The four connection types are a restricted version of this, with the alignment of every merge recorded. Unlike .NET, Python's GIL means parallel branches only pay off for code that releases it. |
| ROS / robotics (perception → state estimation → planning → control) | Separate nodes, but latency-critical chains are composed **in one process** (ROS 2 components, intra-process zero-copy). | The logical modules stay separate while the critical path stays on one thread. |
| Control systems and game loops | Each tick runs sense → estimate → decide → actuate in a fixed order. Estimation is kept separate from the controller or rules. | One clocked main chain per camera, in a fixed, deterministic order. Task logic depends only on the estimate. |

Your proposal (all video processing in one module, outputs to a separate task module that sends
events) is the standard design. I would refine it in four ways:
1. Build it from small modules joined by explicit connection types (inline, fork-join, async
   latest, async lossless), with one clocked main chain per camera and the alignment of every
   merge logged. Framework modules are inline by default; paradigm task logic is async lossless
   by default.
2. Keep the video processing as separate modules with per-step timing.
3. Have task logic also output continuous control values and task variables, not only events.
4. Make the feedback from the state machine an explicit command channel.

## Mapping to code (for the later implementation plan)

- `phonotaxis`:
  - New `Observation` and `TaskOutput` types next to `WorkerResult` (`phonotaxis/resultbus.py`).
  - A `Module` protocol (`step`, optional `step_batch`, `start`, `stop`) and four connection
    classes: `Inline` (plain call), `ForkJoin` (later, when needed), `AsyncLatest` (thread +
    latest-value slot with source `frame_id` and age; generalizes `ProcessWorker(latest_only=True)`)
    and `AsyncLossless` (thread + never-dropping queue, batch runner, lag and backlog).
  - A `MainChain` runner (thread, newest frame from capture, per-step timing, budget checks,
    parameter changes at frame boundaries) and a pipeline builder (for example
    `chain.add(module)`, `chain.add_parallel([a, b])`, `add_async_latest(module)`,
    `add_async_lossless(module)`). `sys.setswitchinterval(0.0005)` at start-up.
  - Framework modules: `Tracker` (from `ContourTracker`), `Kinematics` (extracted from
    `_compute_kinematics_core` without the contingency or points part, keeping
    `@njit(nogil=True)`), `ZoneDetector` (replacing `VideoInterface` zones), `ThresholdDetector`
    (speed/heading/ω with hysteresis and dwell), `ControlMapper`.
  - A `TaskLogic` base class with `step(obs)` and a default `step_batch(observations)`.
  - An `EventSink` (`state_machine.post_event(name_or_idx, t_capture)`) and a `ControlSink`
    (`LatestValue`), usable from any module.
  - `RecordWorker` gains optional `select` and `transform` functions (30 fps selection by
    `frame_id`; crop around `crop_center`).
- `ptparadigms`:
  - `LocomotionTask` (async lossless): points growth/shrink and goal edge. The velocity/ω
    contingency itself can be a configured `ThresholdDetector` in the main chain.
  - `ClickbaitTask` (async lossless): grid, target queue, target-hit edge with dwell time. Its
    per-frame math should be NumPy or `@njit(nogil=True)` (today's `clickbait_processor.py` has
    no Numba-compiled functions).
  - Paradigms delete the GUI-thread latches and `get_latest_state()` polling and read
    `TaskOutput` from the display snapshot.
- This fits the updated review's order. Step 1 (frame IDs, timestamps) gives `Observation` its
  `t_capture`. Step 2 (outputs that bypass the GUI) introduces the event and control sinks, the
  async connection types and task logic. Step 3 (chained strategies) becomes the main chain with
  inline modules and per-step timing.

## Verification (once implemented)

- Unit tests for task logic on synthetic `Observation` sequences: one-frame and dwell edges,
  hysteresis, points growth and shrink using `t_capture`, and reset commands. The same sequence
  fed in different batch sizes, or connected inline instead of async, gives identical outputs.
- Connection semantics: an inline module sees every processed frame; an async-latest consumer
  never waits and logs the correct source `frame_id` and age; an async-lossless consumer
  processes every item in order and reports lag and backlog; queue overflow is reported as an
  error.
- Main-chain isolation: a paradigm module that sleeps 20 ms per batch, or runs a 20 ms NumPy
  computation, on an async-lossless connection does not change the main chain's per-frame
  timing or skip count. It catches up with no lost `Observation`s, and its event timestamps equal
  the triggering frames' `t_capture`. A deliberately GIL-holding module (pure-Python loop, or
  Numba without `nogil`) shows up in the log as raised main-chain step times and a warning.
- Budget enforcement: a slow module connected inline produces a budget warning and counted
  skipped frames, not silent delays.
- Replay a recorded session twice: identical event lists and `frame_id`s, including the pairing
  recorded at latest-value merges.
- Check that the locomotion and clickbait paradigms, refactored onto the shared modules, give the
  same events as today on the same recorded video (except where edges were previously missed).
- LED → sound hardware test (from the earlier plan): event latency is no longer affected by
  GUI load.

## Follow-up questions

> These answers are kept in the order the questions were asked. The first three were written for
> earlier versions of the design (one processing thread, then fast and slow tiers). Their
> reasoning still applies: it explains why modules in the main chain are inline and why paradigm
> code is async lossless by default. The last question describes the current model.

### Doesn't running perception and task logic on one thread cause backpressure?

Only if a frame's total processing time is longer than the frame interval. Even then, the
camera is never blocked.

- **Frame N's task step can't start before frame N's perception finishes**, because it needs
  that frame's result. A separate thread does not change this. What a second thread adds is
  *pipelining*: perception of frame N+1 runs while the task step for frame N is still running.
  That raises throughput but does not reduce the latency of any single frame. It also adds a
  thread wake-up (about 0.05–0.5 ms, with jitter) and contention for Python's GIL.
- **The task step is tiny.** It is a few comparisons and additions per frame (microseconds).
  The frame interval at 210 fps is 4.76 ms. The current benchmark measures capture → display
  slot at 1.6 ms (default pipeline) and 2.9 ms (with locomotion), and that already includes
  the thread hops. If perception plus task logic finishes within the interval, the thread is
  simply idle until the next frame arrives. Nothing waits.
- **Capture stays on its own thread** and hands frames over with latest-only semantics. If
  processing ever runs longer than one interval, the next stale frame is dropped (and counted)
  instead of queued. The camera keeps running and latency stays bounded. The recorder also
  stays on its own thread and receives every frame.
- **Splitting the task logic into a separate thread adds a second place to drop frames.** If
  the task thread uses latest-only, it can skip frames, which breaks edge detection
  (a one-frame target hit can be missed) and accumulation (points are added with the wrong
  `dt`). If it doesn't use latest-only, it needs a queue, and queues are where latency grows.
  (The async-lossless connection solves this with batches; see the last question.)

```
Same thread:   cap N ─► [perception N | task N] ─► outputs N     (idle until N+1)
Two threads:   cap N ─► [perception N] ─hop─► [task N] ─► outputs N
                         [perception N+1] ...   (overlap only helps throughput)
```

### Does "an internal chain with per-stage timing" mean the steps run strictly in sequence?

For a single frame, yes, when the steps depend on each other. Kinematics needs the centroid, and
a SLEAP crop needs the centroid too. A step that needs another step's output can't start until
that step finishes, however many threads there are. "Per-stage timing" only means recording the
start and end time of each step, so the frame log shows where the time went.

Parallelism still helps in three places:
- **Independent branches on the same frame.** Either a fork-join (strictly aligned, waits for
  both) or an async branch whose result returns as a latest value (never waits).
- **Within a step.** OpenCV's internal threads, Numba `parallel`/`nogil`, and the GPU for SLEAP
  all release the GIL and use multiple cores.
- **Across frames, when throughput is the limit.** This is the pipelining described above. Use
  it only if the measured total per-frame time exceeds the frame interval and dropped frames
  are unacceptable.

### Why separate the code users write from the main chain?

Because the framework can't guarantee how fast paradigm code will be. If it were inline, a slow
custom kinematics or task module would delay the next centroid and cause skipped frames for
everything, including zone events and the crop center.

- The main chain holds framework modules with a measured cost (tracker ≈ 1.2 ms, kinematics
  ≈ 0.01 ms per frame), so it keeps up with every frame. The most common latency-critical events
  (zones, speed/heading thresholds) come from here.
- Paradigm code is async lossless by default. A queue that never drops, processed in batches,
  means slow code makes events arrive later but never loses samples or corrupts `dt`. Events keep
  the exact capture time of the frame that triggered them, and the delay is logged.
- **The trade-off:** an event computed by paradigm code pays one extra thread hop plus however
  long that code takes. Anything that needs the lowest latency should use a built-in detector,
  or the paradigm module can be connected inline once it is measured to fit the budget.
- **Why a thread and not a process:** paradigm code will use NumPy and Numba (`nogil=True`), which
  release the GIL, so a thread gives real parallelism with less complexity. The framework still
  measures lag, backlog, and main-chain timing, so a module that holds the GIL is visible in the
  log.

### Do we still need fast and slow tiers, or just modules with these four connection types?

Just modules and connection types, plus the main-chain rules. "Fast tier" and "slow tier" were
one configuration of this model: the main chain with inline framework modules, and paradigm task
logic on an async-lossless connection. That is now the default configuration.

The connection types alone don't guarantee real-time behaviour, so two ideas from the tiers stay
as explicit rules:
1. **One clocked main chain per camera, with a time budget.** It is the only part with a timing
   guarantee, so "real time" has a defined meaning.
2. **Nothing slows the main chain except steps placed inside it.** Async branches return only as
   a latest value with its age, never by making the main chain wait.

The remaining default (paradigm code connects async lossless unless its developer has measured
it and puts it inline) replaces "users can't put code in the fast tier" with "users can, if it
stays within the budget".
