# Video Pipeline — Architecture & Developer Guide

This guide describes how phonotaxis turns camera frames into state-machine events, control
values for sound, and saved data, and how a paradigm plugs its own task rules into that
pipeline. The design rationale is in
`implementation_plans/perception_task_separation_recommendation.md` and
`implementation_plans/connection_model_implementation_plan.md`.

---

## Table of Contents

1. [Overview](#overview)
2. [Architecture](#architecture)
   - [Three layers](#three-layers)
   - [Threads](#threads)
   - [Data flow](#data-flow)
   - [Key classes](#key-classes)
3. [Modules and Connections](#modules-and-connections)
   - [Writing a module](#writing-a-module)
   - [The main chain](#the-main-chain-mainchain)
   - [Async connections](#async-connections)
   - [Frame log](#frame-log-framelog)
4. [Perception: Tracker and Kinematics](#perception-tracker-and-kinematics)
5. [Detectors and Control](#detectors-and-control)
6. [Task Logic](#task-logic)
7. [Events to the State Machine](#events-to-the-state-machine)
   - [EventRouter and VideoInterface](#eventrouter-and-videointerface)
   - [post_event and the control thread](#post_event-and-the-control-thread)
   - [Thread affinity](#thread-affinity)
   - [Garbage collection](#garbage-collection)
8. [Control Values to Sound](#control-values-to-sound)
9. [Recording](#recording)
10. [VideoThread — The Coordinator](#videothread--the-coordinator)
11. [Using the Pipeline in a Paradigm](#using-the-pipeline-in-a-paradigm)
12. [Frame IDs, Capture Time and Drops](#frame-ids-capture-time-and-drops)
13. [Saved Data](#saved-data)
14. [Replay](#replay)
15. [Capture Backends (VideoSource)](#capture-backends-videosource)
16. [Emulation and Examples (No Rig Needed)](#emulation-and-examples-no-rig-needed)
17. [Custom Asynchronous Workers (ResultBus, ProcessWorker)](#custom-asynchronous-workers-resultbus-processworker)
18. [Performance Notes & Tuning](#performance-notes--tuning)
19. [Benchmarks, Probes and the Latency Budget](#benchmarks-probes-and-the-latency-budget)
20. [Module Reference](#module-reference)

---

## Overview

Every camera frame is captured on its own thread, then processed by one ordered **main
chain** on a second thread:

```
tracker -> kinematics -> [detectors / control mappers]
```

The chain produces one `Observation` per frame. A paradigm's **task logic** consumes every
observation, in order, on a third thread. Detectors and tasks emit **events**. Each event
goes straight from the thread that produced it to the state machine and carries the capture
time of its frame. Control values (e.g. a sound's azimuth) go to the sound engine through a
`LatestValue`, which the audio callback reads on every block.

None of this passes through the GUI thread. The GUI only receives a display snapshot at
60 Hz (`frame_processed`) and the newest task output for plots (`task_updated`). A busy GUI
therefore cannot delay or drop an event.

Every processed frame is logged with its `frame_id`, its capture time and the time of each
step. Every event, task variable and command is logged against the `frame_id` it came from.
Replaying a recording reproduces the same observations and events.

---

## Architecture

### Three layers

| Layer | Owner | Output | Where it runs |
|---|---|---|---|
| **Perception**: tracker, kinematics | framework (task-agnostic, shared by every paradigm) | `Observation` per frame | main chain |
| **Task logic**: rules, edge detection, latches | paradigm (`TaskLogic` subclass) | `TaskOutput` (events, control, vars) | its own thread, async lossless |
| **Outputs**: events, control values, logs | framework | state-machine events, `LatestValue`s, HDF5 | the producing thread (no GUI hop) |

Simple rules that need no paradigm code, such as zones or thresholds, are **detectors**.
They are configured rather than subclassed and run inline in the main chain.

The boundary with the state machine:
- Anything evaluated every frame on continuous signals belongs in detectors or task logic.
- Anything about the order and timing of trials (states, timers, outputs, rewards) belongs
  in the state matrix.
- Events are emitted **without looking at the current state**; the state matrix decides
  which events matter in which state.
- Information flows back only through explicit **commands** (`task.command(...)`), applied
  at a frame boundary and logged with the frame from which they took effect.

### Threads

```
capture thread            main-chain thread                       task thread(s)
┌──────────────────┐      ┌──────────────────────────────────┐    ┌───────────────────┐
│ CaptureWorker    │─bus─►│ MainChain                        │    │ AsyncLossless     │
│ (VideoSource)    │      │  tracker → kinematics → detectors│─obs─►  TaskLogic.step  │
└──────────────────┘      └──────────────┬───────────────────┘    └────────┬──────────┘
        │ bus                            │ events, control                 │ events, control
        ▼                                ▼                                 ▼
┌──────────────────┐      EventSink ─► EventRouter._post ─► state_machine.post_event
│ RecordWorker(s)  │                                         (control thread or GUI thread)
│ → ffmpeg         │      LatestValue ─► StreamingSoundPlayer (audio callback thread)
└──────────────────┘
                          VideoThread (QThread): starts/stops everything,
                          emits frame_processed / task_updated at display_fps
```

| Thread | Runs | Must not |
|---|---|---|
| Capture | `CaptureWorker` / `FileCaptureWorker`: reads the camera, stamps `frame_id` and clocks, publishes on the `ResultBus` | do any processing |
| Main chain | tracker, kinematics, inline detectors and modules | block (no I/O, no GUI calls) |
| Task (one per task) | `TaskLogic.process` on every observation | use the wall clock |
| Recorder (one per recorder) | `RecordWorker` → ffmpeg | — |
| Frame-log writers | `FrameLog` column stores (main chain, one per task) | — |
| `VideoThread` | start-up, shutdown, display at `display_fps` | process frames |
| Control (optional) | `StateMachine` and its timers (`SessionController(threaded=True)`) | — |
| Audio callback | `StreamingSoundPlayer` mixing and steering | allocate or lock |
| GUI | widgets, plots, the controller's logging | be on the event path |

### Data flow

```mermaid
graph TD
    Src[VideoSource<br/>CV2 / Aravis / PySpin / ReplaySource] --> Cap

    subgraph CaptureThread ["Capture thread"]
        Cap(CaptureWorker / FileCaptureWorker<br/>frame_id, t_capture_ns)
    end
    Cap -->|ResultBus 'capture'| Chain
    Cap -->|ResultBus 'capture'| RW

    subgraph ChainThread ["Main-chain thread"]
        Chain[Tracker] --> Kin[Kinematics<br/>Observation] --> Det[Detectors / ControlMapper]
    end

    subgraph TaskThread ["Task thread (async lossless)"]
        Task[TaskLogic.step]
    end
    Kin -->|observations Topic| Task

    Det -->|Events| Sink[EventSink]
    Task -->|Events| Sink
    Sink -->|EventRouter._post| SM[StateMachine.post_event<br/>control thread]
    Det -->|control| LV[LatestValue]
    Task -->|control| LV
    LV --> Snd[StreamingSoundPlayer<br/>audio callback]
    SM -->|integerOutput| Snd

    subgraph RecordThreads ["Recorder threads"]
        RW[RecordWorker<br/>select / transform] --> FF[ffmpeg]
    end

    Chain -.->|newest packet, 60 Hz| VT[VideoThread] -.->|frame_processed, task_updated| GUI[GUI]
```

### Key classes

| Class | Module | Responsibility |
|---|---|---|
| `VideoSource`, `CV2VideoSource`, `ReplaySource` | `videosource` | Camera / file interface; frames with metadata (`FrameInfo`) |
| `CaptureWorker`, `FileCaptureWorker` | `videoworkers` | Capture thread; `frame_id`, capture clock, camera drop counter |
| `MainChain` | `pipeline` | Ordered inline modules on one thread; per-step timing; budget |
| `Module`, `FunctionModule` | `pipeline` | A computation: `step(input) -> output` |
| `AsyncLatest`, `AsyncLossless` | `pipeline` | Connections to modules on their own thread |
| `Topic`, `LatestValue` | `pipeline`, `latest` | Publish/subscribe of outputs; newest-value slot with frame and age |
| `FrameLog` | `pipeline` | One row per processed frame, in columns |
| `ContourTracker` (`Tracker` module) | `videoworkers` | Mask → threshold → largest contour → centroid, orientation |
| `Kinematics` | `kinematics` | Tracker output → `Observation` |
| `ZoneDetector`, `ThresholdDetector`, `EdgeDetector` | `detectors` | Events with dwell and hysteresis, in capture time |
| `ControlMapper` | `detectors` | One observation variable → a control parameter |
| `TaskLogic` | `task` | Base class of a paradigm's task rules |
| `Observation`, `Event`, `TaskOutput` | `pipeline` | Data contracts between the layers |
| `EventSink` | `pipeline` | Records every event and passes it to listeners |
| `EventRouter`, `VideoInterface` | `videomodule` | Event names → state-matrix indices; posts to the state machine |
| `RecordWorker`, `EveryNth`, `CropTransform` | `videoworkers` | Video files with sidecars; frame selection; crops |
| `VideoThread` | `videomodule` | Owns and wires all of the above for one camera |
| `ControlThread` | `controlthread` | Optional thread for the state machine and its timers |
| `StreamingSoundPlayer` | `soundengine` | Persistent audio stream; triggered and steered sounds |

---

## Modules and Connections

The pipeline is built from **modules**, which are only computations (`step(input) ->
output`), joined by **connections**, which decide the thread and the timing alignment. A
module does not know which thread it runs on, so the same module can run inline, async or
offline in a test.

| Connection | How | Thread | Alignment |
|---|---|---|---|
| Inline | `chain.add(module)` / `video_thread.add_module(module)` | Main chain | Same frame; its time adds to the chain's |
| Async, latest | `AsyncLatest(module, source_topic)` | Its own | Newest input only (skips counted); read with `packet.read_latest(name)`, with its source frame and age logged |
| Async, lossless | `AsyncLossless(module, source_topic)` / `video_thread.add_task(task)` | Its own | Every input, in order, processed in batches (`step_batch`); lag and backlog reported; queue overflow is an error |
| Fork-join | `chain.add_parallel([...])` | — | Reserved; raises `NotImplementedError` until a measurement needs it |

How to choose:
- **Inline** for anything cheap that must be on every frame with no extra latency (tracking,
  kinematics, zones, thresholds, control mapping).
- **Async lossless** for task logic, or anything that must see every frame in order but may
  lag a little (its outputs are independent of batching).
- **Async latest** for slow analysis (e.g. pose estimation) whose newest result is enough.

### Writing a module

```python
from phonotaxis.pipeline import Module

class Speed(Module):
    name = 'speed'
    def step(self, packet):                       # inline: input is the FramePacket
        obs = packet.get('kinematics')            # an earlier module's output
        return {'fast': obs.velocity > 200}
    def log_fields(self, out):                    # scalars saved in the frame log
        return {'fast': out['fast']}

video_thread.add_module(Speed())                  # runs on every processed frame
```

- `packet.frame` holds `frame_id`, `image`, `t_capture_ns`, `t_capture_source`, `wall_time`
  and the other clocks.
- `packet.get(name)` returns an earlier module's output in this frame.
- `packet.events` collects the events of this frame (detectors append to it).
- Optional methods: `update(**params)` (parameter changes), `start()`, `stop()`,
  `step_batch(xs)` (async lossless), `log_fields(out)`.
- `FunctionModule(name, fn)` wraps a plain function.
- Rules for `step`: no blocking I/O, no GUI calls, no wall clock for time (use
  `t_capture_ns`). Use NumPy or `@njit(nogil=True)` for per-frame math.

### The main chain (`MainChain`)

- **Frames:** in live mode it takes the newest captured frame and counts the ones it skipped
  (`chain.skipped`). In replay mode it processes every frame in order.
- **Order and timing:** it runs the inline modules in order and stamps each step's duration.
- **Budget:** it checks a time budget of 70% of the interval between processed frames at
  p99. If it is exceeded, it warns and names the slow steps.
- **Tracking slower than the camera** (`process_every`, set with
  `video_thread.set_tracking_fps(fps)` or `VideoThread(..., tracking_fps=fps)`): the chain
  processes only frames with `frame_id % k == 0`, k = round(camera fps / fps), so the
  processed frames stay evenly spaced (on a 210 fps camera: 50 → k = 4, 52.5 fps;
  70 → k = 3; 60 is halfway, and the rig camera's 209.9 fps gives k = 3). k follows the measured camera rate, with some hysteresis.
  `video_thread.tracking_fps` is the rate in use. The frames left out are counted in
  `chain.decimated`, not `skipped`. Everything downstream (kinematics, detectors, tasks,
  frame log, display) sees only the processed frames, so a smoothing window or dwell given
  in frames spans k times longer; anything in seconds is unchanged. Recorders still get
  every captured frame.
- **Errors:** an exception is recorded on that frame and the frame's remaining steps are
  skipped. A failed `update` warns. The chain keeps running.
- **Parameter changes** (`chain.update(name, **params)`, `video_thread.update_module(...)`,
  `set_threshold`, the mask setters, `set_kinematics`) are applied between frames, so a module
  never sees a half-applied change. `chain.add` is safe while running.
- **Output:** every `FramePacket` is published on `chain.output` (a `Topic`) for async
  consumers and kept in `chain.last_packet` for the display.
- **Thread switching:** at start-up the chain sets the interpreter's switch interval to 0.5 ms
  (`sys.setswitchinterval`), so a Python-heavy thread cannot hold the GIL for 5 ms.

### Async connections

```python
from phonotaxis.pipeline import AsyncLatest, AsyncLossless

pose = AsyncLatest(PoseModel(), video_thread.chain.output, name='pose')
# in a later inline module:   latest = packet.read_latest('pose')   # value, frame_id, age

counter = AsyncLossless(MyCounter(), video_thread.observations, name='counter',
                        capacity=100_000, lag_warning_ms=20.0)
counter.output.subscribe_callback(lambda out: ...)
```

`AsyncLossless` warns when its lag (now − capture time of the item) exceeds
`lag_warning_ms`; `float('inf')` disables the warning (done automatically for tasks in
replay, where capture times come from the recording's clock). Its `overflow` count is
reported by `drop_counts()['tasks']` and should always be 0.

### Frame log (`FrameLog`)

One row per processed frame:
- `frame_id` and the clocks;
- `dur_us.<module>`: the time of each step;
- `<module>.<field>`: each module's `log_fields` (e.g. `kinematics.velocity`);
- `merge.<source>.frame_id` / `.age_us`: the alignment of each latest-value merge;
- `events`: number of events on this frame;
- `error` and `params_changed`.

Rows are queued, and a writer thread stores them in chunked NumPy columns (about 8 bytes per
column per frame). `frame_log.arrays()` returns the columns; `frame_log.save(h5group)` writes
them. Each task has its own `FrameLog` with one row per observation.

---

## Perception: Tracker and Kinematics

### ContourTracker

`ContourTracker` (inline as the `contour_tracker` module) performs the standard dark-object
tracking:

1. Apply an optional circular or rectangular mask (cached after first computation).
2. Invert the grayscale frame and apply a Gaussian blur.
3. Threshold to a binary frame and close holes in blobs.
4. Find external contours; select the largest one above `minarea`.
5. Compute centroid and orientation from image moments.

It returns `frame` (the display image, grayscale or binary per `mode`), `points`
(`((cX, cY),)`, or `((-1, -1),)` when nothing is tracked), `contour`, `orientations` and
`area`. Settings: `set_threshold`, `set_minarea`, `set_circular_mask([cx, cy, r])`,
`set_rectangular_mask([x1, y1, x2, y2])`, `disable_mask()`, `set_mode()` on the
`VideoThread`. The centroid of every tracked frame is also written to
`video_thread.tracker_center` (a `LatestValue`, used by `CropTransform`).

### Kinematics and `Observation`

`Kinematics` (`phonotaxis/kinematics.py`) is always the second module of the chain. It
turns the tracker output into one `Observation` per frame:

| Field | Meaning |
|---|---|
| `frame_id`, `t_capture_ns`, `t_capture_source` | Identity and capture time of the frame (`t_capture_s` property in seconds) |
| `x`, `y`, `orientation`, `area` | Smoothed position and orientation; `x = y = -1` when nothing was tracked |
| `velocity` (px/s), `heading` (rad), `angular_velocity` (rad/s) | Smoothed derivatives |
| `dt` | Seconds since the previous tracked sample (NaN if none) |
| `valid` | False when nothing was tracked |
| `wall_time` | `time.time()` of the frame, for the existing saved columns |

- **Time base** (`dt_mode`):
  - `'timestamp'` (default) uses the frames' capture times, i.e. the measured frame interval.
    This is required for FLIR cameras, whose interval fluctuates.
  - `'nominal'` uses `frame_id` gaps × 1/fps. Only valid for a camera shown to have a fixed
    interval.

  Velocities are differences over the time since the last *tracked* sample, so skipped,
  dropped or untracked frames don't distort them.
- **Smoothing:** moving average over `smoothing_window` tracked samples (default 10);
  orientation is averaged as an axial angle.
- **Changing settings:** `video_thread.set_kinematics(smoothing_window=..., dt_mode=...,
  reset=True)`. Use `reset=True` at a trial start if the history should not carry over. The
  settings are saved as the attributes `kinematics_dt_mode` and `kinematics_smoothing_window`
  of `/videoTracking`.
- **Numba:** the numeric core (`kinematics_core`) is compiled with `@njit(nogil=True)` when
  Numba is installed (about 1 µs per frame) and runs as plain Python otherwise (about
  8 µs). Both give the same numbers. Numba is optional.

Observations are published on `video_thread.observations` (a `Topic`) for tasks and other
async consumers.

---

## Detectors and Control

Detectors (`phonotaxis/detectors.py`) are configured, not subclassed. Each one runs inline
(`video_thread.add_module(det)`) or inside task logic (`det.process(obs)`). Edges are
computed in capture time:
- `{name}in` / `{name}out` events (`Event`);
- `min_dwell_s`: the edge is emitted on the frame that completes the dwell, and
  `t_onset_ns` marks where the level changed (`min_dwell_out_s` for the falling edge);
- with no dwell, a visit that lasts one frame still gives `in` and `out`;
- `update(rearm=True)` forgets the current level, so a level that is already high gives an
  `in` on the next frame (used at trial or session start).

| Class | What it does |
|---|---|
| `ZoneDetector(zones, min_dwell_s)` | Circular and rectangular zones (`{'port': ('circular', (cx, cy, r))}`); frames where nothing is tracked count as outside. `update(add_zone=..., remove_zone=..., zones=...)`; `inside()` |
| `ThresholdDetector(name, ranges, hysteresis, min_dwell_s, require_valid)` | Active while every listed `Observation` variable is inside its `(low, high)` range (`None` = unbounded), with hysteresis; `.active` is the level |
| `EdgeDetector(name, min_dwell_s, min_dwell_out_s)` | The edge logic on its own: `update(raw, frame_id, t_ns)` returns an `Event` or None; `rearm()`. For task logic with custom conditions |
| `ControlMapper(param, variable, mapping, in_range, out_range, table, clip, target, output)` | One variable mapped linearly or through a table to `{param: value}`, written to a `LatestValue` with the frame's id and capture time. Besides `Observation` fields it offers `target_distance` and `target_bearing` once a `target` is set |

`ControlMapper` writes nothing on frames where nothing is tracked, so the reader sees the
value age and can fade (the sound engine does).

---

## Task Logic

A paradigm's rules live in a `TaskLogic` subclass (`phonotaxis/task.py`):

```python
from phonotaxis.task import TaskLogic
from phonotaxis.pipeline import Event, TaskOutput
from phonotaxis.detectors import ThresholdDetector

class MyTask(TaskLogic):
    name = 'mytask'

    def __init__(self):
        super().__init__()
        self.running = ThresholdDetector('running', {'velocity': (100.0, None)})
        self.on_reset()

    def declare_events(self):                # for the StateMatrix inputs
        return ['Goalin', 'Goalout']

    def on_reset(self, trial=None):          # a command: task.command('reset', trial=3)
        self.points, self.prev_t, self.done = 0.0, None, False

    def step(self, obs):                     # obs.t_capture_s only, never the wall clock
        self.running.process(obs)
        t = obs.t_capture_s
        dt = 0.0 if self.prev_t is None else t - self.prev_t
        self.prev_t = t
        if self.running.active:
            self.points += 100 * dt
        events = []
        if self.points >= 50 and not self.done:          # latch: fire once per trial
            self.done = True
            events.append(Event('Goalin', obs.frame_id, obs.t_capture_ns, self.name))
        return TaskOutput(obs.frame_id, obs.t_capture_ns, events,
                          control={}, vars={'points': self.points})

task = MyTask()
video_thread.add_task(task)                  # async lossless: every observation, in order
```

- **`step(obs) -> TaskOutput`**: `events` (list of `Event`), `control` (dict written to
  `control_output`, see [Control Values to Sound](#control-values-to-sound)), `vars` (saved
  per observation and shown in plots).
- **Edge detection and latches** (fire once, dwell, hysteresis) belong in the task, never in
  the GUI.
- **Events are emitted without checking the state machine's state.**
- **Commands** (`task.command(name, **kw)` calls `on_<name>(**kw)`):
  - thread-safe; applied before the next observation;
  - recorded in `task.command_log` with the `frame_id` from which they took effect.
  Send them at trial boundaries (`prepare_next_trial`): new targets, thresholds, resets.
- **Determinism:** the outputs do not depend on how observations are batched (tested), and
  `run_task(task, observations)` runs a task synchronously, for tests and offline analysis.
  Task rules can be tested on synthetic `Observation` sequences with no video, Qt or hardware.
- **Display:** `video_thread.task_updated(name, TaskOutput)` is emitted at the display rate
  for plots; `video_thread.task_output(name)` returns the newest output with its frame and age.
- Add tasks **before** `video_thread.start()` so no observation is missed.

Examples in `ptparadigms`: `locomotion_task.py` (`LocomotionTask`: contingency, points,
`Goalin`) and `clickbait_task.py` (`ClickbaitTask`: grid of targets, dwell, `Targetin`).

---

## Events to the State Machine

The `EventSink` (`video_thread.events`) records every event from detectors and tasks
(saved in `/videoTracking/events`), stamps the probe `event.<name>`, and passes each event
to its listeners.

### EventRouter and VideoInterface

`EventRouter(video_thread, inputs, event_offset)` numbers `{input}in` / `{input}out` with
the `StateMatrix` convention (video events first). Events whose names are not in its mapping
are ignored, so several routers can share one `VideoThread`.

```python
from phonotaxis.videomodule import EventRouter

router = EventRouter(video_thread, inputs=['Goal'])          # Goalin = 0, Goalout = 1
router.connect_state_machine(controller.state_machine)
arduino_offset = len(router.get_events())
```

- Each event is posted from the pipeline thread that produced it, with
  `state_machine.post_event(index, t_capture_ns, t_capture_source, frame_id)` (probe
  `router`). It never passes through the GUI thread.
- Events are forwarded only while the state machine is active. When it becomes active,
  `on_activated()` is called.
- `via_gui=True` keeps the older path (`VideoThread.event_emitted`, a queued signal to the
  GUI thread, then `process_input`), for comparison only.

`VideoInterface` is an `EventRouter` whose zones are evaluated by a `ZoneDetector` in the
main chain, on every processed frame:
- The API is unchanged: `add_zone`, `remove_zone`, `get_events`, `connect_state_machine`,
  `zones`, `zone_states`.
- `min_dwell_s` sets a dwell for all zones.
- When the state machine starts, the zones are re-armed, so an animal already inside a zone
  gives an `in`.
- Without a video thread, `on_frame_processed(t, frame, points)` evaluates the zones on the
  given points, as before.

### `post_event` and the control thread

`post_event` and `process_input` can be called from any thread:
- From the state machine's own thread the call is direct.
- From another thread the event is queued to the state machine's thread and processed in
  order with its timers. `post_event` never blocks.

Where that thread is:
- **Default** (`SessionController(threaded=False)`): the state machine lives in the GUI
  thread, so a queued event waits for the GUI's event loop. It still skips the display path.
- **`SessionController(threaded=True)`** (paradigms read `config.THREADED_STATE_MACHINE`,
  default False): the state machine and its timers move to a `ControlThread`
  (`phonotaxis/controlthread.py`). Events then never wait for the GUI. Control calls from
  other threads (`set_state_matrix`, `start`, `stop`, `force_state`, `pause`/`resume`, ...)
  are marshalled to the control thread and block until done. Call
  `controller.close_control_thread()` in `closeEvent`.

Logged with each event: the controller logs `source_timestamp` (when the event happened at
its source: the frame's capture time, perf_counter ns, -1 if unknown) and
`t_capture_source`, next to `timestamp` (wall time when the state machine processed it), in
`/events`. The attributes `clock_pair_time` and `clock_pair_perf_counter_ns` convert between
the two clocks; `timestamp − source_timestamp` is the event's latency.

Note: an event that arrives while the state machine is paused (between trials) is logged on
arrival and again when `resume()` processes it.

### Thread affinity

With `threaded=True`:

| Connection | Runs in |
|---|---|
| Events (`post_event`, `process_input` from Arduino/emulator/video) | Control thread (queued) |
| Controller logging (`eventLogged`, `stateChanged`) | GUI thread (queued) |
| `outputChanged` → Arduino / emulator slots | Their thread (the GUI thread), queued: serial writes stay on the thread that already did them, so no lock is needed |
| `integerOutput` → `StreamingSoundPlayer` / `SoundPlayer` (plain callables) | Control thread, direct |

### Garbage collection

`gui.create_app` installs `gcguard.GuiThreadGC` unless `config.GC_IN_GUI_THREAD = False`.
Python's cyclic collector then runs on a GUI-thread timer instead of in whichever thread
happens to allocate. That avoids collector pauses in the pipeline and audio threads, and the
destruction of Qt objects off their thread, which can crash PyQt.

---

## Control Values to Sound

Continuous control (e.g. steering a sound's azimuth with the animal's bearing to a target)
goes through a `LatestValue` read by the audio callback on every block
(`StreamingSoundPlayer.steering`), never through the GUI or the state machine:

```python
from phonotaxis.detectors import ControlMapper
from phonotaxis.soundengine import StreamingSoundPlayer, PannedTone

player = StreamingSoundPlayer(device=config.SOUND_DEVICE, steered_sound=PannedTone(freq=4000))
video_thread.add_module(ControlMapper('azimuth', 'target_bearing', in_range=(-3.14, 3.14),
                                      out_range=(-1, 1), target=(320, 240),
                                      output=player.steering))
# or from task logic:  video_thread.add_task(task, control_output=player.steering)
player.connect_state_machine(controller.state_machine, steering_on=100, steering_off=101)
```

- Values older than `max_age_s` fade the steered sound out; it fades back in when values
  return.
- The per-block DAC log (`player.append_to_file(h5)`, group `/soundLog`) records, for every
  audio block, the `frame_id` and age of the steering value used and the sounds started.
- See `docs/sound_engine_guide.md` for the engine itself.

---

## Recording

`RecordWorker` subscribes to the raw captured frames (`'capture'`), so recording never waits
for processing. It launches `ffmpeg` on the first frame of each recording session.

- **Sessions:** each `start_recording` defines a session starting at that instant;
  `stop_recording` ends it. Frames are assigned to a session by their *capture* time, so
  frames still queued from before `start_recording` are excluded and frames captured before
  `stop_recording` are still written. A file is finalised shortly (`stop_grace`, 0.1 s)
  after `stop_recording`; a new `start_recording` always starts a new file.
- **Encoder:** `h264_nvenc` by default. `start_recording` probes the requested encoder once
  per process (`videoworkers.encoder_available`, ~30 ms test encode) and falls back to
  `libx264` if it cannot be opened.
- **Sidecar:** `<video>.frames.csv` has one row per written frame (`frame_id`,
  `camera_frame_id`, `t_capture_ns`, `t_capture_source`, `t_arrival_ns`, `hw_timestamp_ns`,
  `wall_time`, plus any transform columns). Drops show up as `frame_id` gaps and are counted.

**Frame selection and transforms** (`RecordWorker(select=..., transform=...)`, or extra
recorders with `video_thread.add_recorder(name, select, transform)`):
- **`EveryNth(k)`** keeps frames with `frame_id % k == 0`, for example a 30 fps copy of a
  210 fps camera. Selection is by `frame_id`, so drops don't shift the grid, and drops are
  counted among the selected frames only.
- **`CropTransform(size, video_thread.tracker_center, update_every=1)`** crops the raw image
  around the last tracked centroid.
  - The crop is clamped inside the image, and zero-padded if needed, so every frame has the
    same size.
  - The sidecar gets `crop_x`, `crop_y`, `crop_w`, `crop_h` and `crop_center_frame_id`.

```python
from phonotaxis.videoworkers import EveryNth, CropTransform

video_thread.record_worker.select = EveryNth(7)                       # full frame, 30 fps
crop = video_thread.add_recorder('crop', transform=CropTransform(480, video_thread.tracker_center,
                                                                 update_every=7))
video_thread.start_recording(full_path, fps=30)
crop.start_recording(crop_path, fps=210)
```

`video_thread.tracker_center` is a `LatestHistory`: it keeps the last centroids by frame,
so each frame is cropped around the centroid of the newest tracked frame *at or before it*,
even while the recorder runs behind the tracking (it buffers up to 2 s, e.g. while ffmpeg
starts). With tracking slower than the camera (`set_tracking_fps`), that centroid is
usually up to k − 1 frames old, a few more when the recorder gets a frame before the
tracking has processed it (`crop_center_frame_id` says which; on the rig with k = 3: 0–4). The locomotion paradigm records the full image on the tracking grid
(`EveryNth(video_thread.process_every)`) and a 480×480 crop at the camera rate.

---

## VideoThread — The Coordinator

`VideoThread` (a `QThread`) builds and owns, for one camera:
- the capture worker;
- the main chain with the tracker and `kinematics` inline;
- the `observations` topic, the `events` sink and `tracker_center`;
- the tasks (`add_task`), each with its connection and log;
- the recorder and extra recorders;
- the frame log;
- any legacy `ProcessWorker`s.

Its `run()`:
1. Starts the capture thread and waits (5 s) for the source to open.
2. Starts the frame log, the tasks, the main chain, the process workers and the recorders.
3. **Display loop.** At `display_fps` (default 60 Hz) it emits the newest main-chain frame
   on `frame_processed` and the newest output of each task on `task_updated`, but only once
   the GUI thread has taken the previous signal (`_DisplayAck`). Frames in between are not
   emitted, so the Qt queue cannot build up a backlog: after the GUI thread was busy it gets
   the newest frame, not the ones it missed. Nothing in the pipeline waits for the GUI, and
   every frame is still processed and logged. It also follows the measured frame rate (see
   *Frame rate* below).
4. **Shutdown:** capture first, then the chain, then the tasks (which drain their queues),
   then workers and recorders, then the frame log, so queued frames are still processed and
   written.

`frame_processed` runs at display rate, not camera rate. **Do not detect events in its
slot:** short events fall between display frames. Use a detector or task logic.

**Public API:**

| Method / property | Description |
|---|---|
| `frame_processed` signal | `(float, np.ndarray, tuple, object)`: wall time, display frame, points, contour (display rate) |
| `task_updated` signal | `(str, TaskOutput)`: newest output of each task (display rate) |
| `event_emitted` signal | `(Event)`: every event, queued to the GUI thread (for displays; not on the event path) |
| `camera_error_signal` signal | `(str)`: camera open failure or main-chain error |
| `set_threshold`, `set_minarea`, `set_mode` | Tracker settings |
| `set_circular_mask`, `set_rectangular_mask`, `set_rectangular_mask_from_center`, `disable_mask`, `get_mask` | Mask |
| `set_kinematics(**params)` | `smoothing_window`, `dt_mode`, `fps`, `reset` |
| `add_module(module)` | Inline module at the end of the main chain |
| `update_module(name, **params)` | Parameter change applied between frames |
| `add_task(task, capacity, lag_warning_ms, control_output)` | Task logic on every observation (async lossless) |
| `task_output(name)` | Newest `TaskOutput` with its frame and age |
| `add_recorder(name, select, transform)` | Extra `RecordWorker` |
| `start_recording(filepath, fps, encoder)` / `stop_recording()` | Default recorder |
| `chain`, `kinematics`, `observations`, `events`, `tracker_center`, `frame_log`, `tasks`, `record_worker`, `recorders`, `result_bus` | Pipeline objects |
| `timestamps`, `frame_ids`, `t_capture_ns`, `t_capture_source`, `points` | Tracking data, read from the frame log |
| `drop_counts()` | Frames lost or skipped at each step |
| `add_process_worker(worker)` | Legacy asynchronous worker (see below) |
| `paused` | Pause/resume file playback |
| `append_to_file(h5file)` | Save `/videoTracking` (see [Saved Data](#saved-data)) |
| `stop()` | Graceful shutdown |

---

## Using the Pipeline in a Paradigm

### Zones only

```python
from phonotaxis.videomodule import VideoThread, VideoInterface

video_thread = VideoThread(camera_index=0, tracking=True)
video_thread.set_circular_mask([320, 240, 180])

interface = VideoInterface(video_thread=video_thread,
                           zones={'init_zone': ('circular', (320, 240, 40))},
                           event_offset=0, min_dwell_s=0.0)
interface.connect_state_machine(controller.state_machine)
video_thread.frame_processed.connect(video_widget.update_frame)   # display only
video_thread.start()
```

### Task logic

```python
from phonotaxis.videomodule import VideoThread, EventRouter
from locomotion_task import LocomotionTask

VIDEO_INPUTS = ['Goal']                         # gives Goalin, Goalout

class Paradigm(QtWidgets.QMainWindow):
    def __init__(self):
        ...
        self.video_thread = VideoThread(camera_index=config.CAMERA_INDEX, tracking=True)
        self.task = LocomotionTask(point_threshold=300)
        self.video_thread.add_task(self.task)              # before start()
        self.router = EventRouter(self.video_thread, inputs=VIDEO_INPUTS)
        self.controller = SessionController(..., threaded=getattr(config, 'THREADED_STATE_MACHINE', False))
        self.router.connect_state_machine(self.controller.state_machine)
        self.video_thread.task_updated.connect(self._on_task_updated)   # plots
        self.video_thread.start()

    def prepare_next_trial(self, next_trial):
        self.video_thread.set_kinematics(reset=True)
        self.task.command('set_params', velocity_threshold=...)
        self.task.command('reset', trial=next_trial)
        ...                                                # build the StateMatrix

    def save_to_file(self):
        ...
        self.video_thread.append_to_file(h5file)
        self.task.append_to_file(h5file)                   # task's own session log, if any

    def closeEvent(self, event):
        self.video_thread.stop()
        self.controller.close_control_thread()
        ...
```

`ptparadigms/locomotion_action_space.py` is the full worked example (task, router, streaming
sound, threaded state machine). `docs/paradigm_guide.md` covers the paradigm file structure.

---

## Frame IDs, Capture Time and Drops

### Frame identity

The capture worker numbers frames `0, 1, 2, ...`. The `frame_id` travels with the frame
through the chain, the `Observation`, the task output, every event, every control value and
the recorder sidecar, so everything can be matched to the frame it came from.
`WorkerResult.timestamp` and `wall_time` stay the wall-clock (`time.time()`) arrival time, as
saved in existing data files.

### Capture time and its source

`t_capture_ns` is the best estimate of when the frame was captured, on the `timing.now_ns()`
clock (`time.perf_counter_ns`, monotonic). `t_capture_source` says where it came from
(`timing.CaptureClock`, saved as an integer):

| Code | Name | When | How |
|---|---|---|---|
| 0 | `CAMERA` | The source provides a valid hardware timestamp | `hw + offset`; `ClockMapper` estimates the offset as the minimum of `arrival − hw` over 2 s, which follows clock drift |
| 1 | `HOST` | No hardware timestamp (OpenCV cameras), or an invalid one | `t_arrival_ns − config.CAMERA_LATENCY_OFFSET_MS` (default 0) |
| 2 | `FILE` | Video file (`FileCaptureWorker`) | `t0 + frame_id / file_fps`, deterministic |
| 3 | `SIDECAR` | Replay of a recording with a sidecar (`ReplaySource`) | The original value |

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

### Frame rate: reported and measured

A camera does not always deliver the rate it was asked for. A FLIR camera accepts
`AcquisitionFrameRate` = 210 but delivers at most about 1 / exposure time: 50 fps with a
20 ms exposure (measured on the rig, 2026-12-08). Its `AcquisitionResultingFrameRate` says
what it delivers; `AravisVideoSource.fps` / `PySpinVideoSource.fps` (ptparadigms) report
that, `requested_fps` the set rate, and they print a warning when the two differ.

The framework does not rely on the source either. The capture worker measures the rate
from the capture times (`CaptureWorker.measured_fps`, `FrameRateMeter`: camera frame-counter
steps per second, so drops do not lower it). About a second after the start,
`VideoThread.fps` switches from the reported to the measured rate; the main chain's time
budget, the recording frame rate and `Kinematics(dt_mode='nominal')` use it.
`VideoThread.reported_fps` keeps the reported value, and if they differ by more than 3 %
a warning is printed and `fps_measured(measured, reported)` is emitted.
`SimulatedCamera(fps=50, reported_fps=210)` reproduces the FLIR case; example 1 shows it
(`--fps 50 --report-fps 210`).

### Keep the GUI thread free

The display and plots are fed from the GUI thread, so anything slow there shows up as a
frozen or lagging video, even though the pipeline itself keeps up. Two calls used to block
it when a session started, and now return at once:

- `start_recording()` used to test the encoder (an ffmpeg run of about 0.4 s); the test is
  now done in the background when the recorder is created, and the file is opened on the
  record thread.
- `SoundPlayer.play()` (also the fallback when the streaming player cannot open the sound
  card) opened a PortAudio stream on the caller's thread for every sound, tens of ms each,
  e.g. one per point earned. It now plays on its own thread. Prefer the streaming player
  (`create_player(backend='stream')`), which never opens a stream per sound.

In a paradigm, keep work in `frame_processed` / `task_updated` slots short; anything that
can wait belongs on another thread.

### Drop counters

`VideoThread.drop_counts()` returns the frames lost or skipped at each point. In a healthy
live session everything except `main_chain` is 0; `main_chain` > 0 means the chain fell
behind the camera.

| Key | Meaning |
|---|---|
| `camera` | Gaps in the camera's frame counter (frames never delivered); `None` if the camera has no counter |
| `main_chain` | Frames the main chain skipped because a newer one was waiting |
| `bus` | Items overwritten in each `ResultBus` subscription, by publisher |
| `skipped` | Inputs skipped by `latest_only` `ProcessWorker`s |
| `recorder`, `recorders` | Frames lost before being written to video (default and extra recorders) |
| `frame_log` | Rows lost because the log writer fell behind |
| `tasks` | Observations lost because a task's queue overflowed (an error) |

---

## Saved Data

`video_thread.append_to_file(h5file)` writes `/videoTracking`:

| Path | Content |
|---|---|
| `/videoTracking/timestamps`, `centroid_x`, `centroid_y` | As before (wall time, centroid) |
| `/videoTracking/frame_id`, `t_capture_ns`, `t_capture_source` | Frame identity and capture time |
| `/videoTracking` attributes | `kinematics_dt_mode`, `kinematics_smoothing_window` |
| `/videoTracking/frameLog` | The full frame log (one row per processed frame) |
| `/videoTracking/events` | Every pipeline event: `name`, `frame_id`, `t_capture_ns`, `t_onset_ns`, `source`, `t_emit_ns` |
| `/videoTracking/tasks/<name>` | One row per observation (`frame_id`, `t_capture_ns`, the task's `vars`), plus `commands/` |

The controller writes `/events` (state-machine events, with `source_timestamp` and
`t_capture_source`, and the clock-pair attributes). `StreamingSoundPlayer.append_to_file`
writes `/soundLog`. Recorders write the video and its `.frames.csv` sidecar.

---

## Replay

`ReplaySource(video)` reads the recorder's sidecar, so every frame keeps its original
`frame_id` and `t_capture_ns` (`t_capture_source = SIDECAR`).
`VideoThread(ReplaySource(video), replay=True, tracking=True)` processes every frame in
order, as fast as possible; tasks and detectors give the same events as in the live session
(given the same frames). `devel/replay_session.py <video> [--log live.h5]` does this headless
and writes the frame log. With `--log`, it reproduces the latest-value pairings recorded in a
previous log (`merge_plan_from_log`), so two replays give identical results.

---

## Capture Backends (VideoSource)

`VideoSource` (`phonotaxis/videosource.py`) is the camera interface. `CV2VideoSource`
handles OpenCV cameras and files. The FLIR backends, `AravisVideoSource` and
`PySpinVideoSource`, are in `ptparadigms/custom_videosources.py`; `devel/devel_sources.py`
opens any of them from a spec such as `aravis:0`. To add a backend, subclass it and pass the instance to
`VideoThread`:

```python
from phonotaxis.videosource import VideoSource, FrameInfo
from phonotaxis.timing import now_ns

class MyCamera(VideoSource):
    provides_hw_timestamps = True
    provides_frame_ids = True

    def open(self) -> bool: ...
    def read(self):                                   # required
        img, _, _ = self._grab()
        return True, img
    def read_frame(self) -> FrameInfo:                # optional: metadata
        img, hw_ns, cam_id = self._grab()             # camera-specific
        return FrameInfo(True, img, now_ns(), hw_timestamp_ns=hw_ns, camera_frame_id=cam_id)
    def release(self): ...
    fps = property(lambda self: ...)
    frame_width = property(lambda self: ...)
    frame_height = property(lambda self: ...)

video_thread = VideoThread(camera_index=MyCamera(), tracking=True)
```

`hw_timestamp_ns` must be in nanoseconds on the camera's clock. It is validated at run time,
so a camera that reports zeros falls back to host time instead of failing. The rest of the
pipeline needs no changes.

**Choosing the source without code changes.** `phonotaxis.sources.open_source(spec)` turns a
short string into a source: `mouse`, `synthetic[:figure8|circle|still]`, `synthetic-host`,
`cv2:N`, `file:PATH`, `replay:PATH`, `aravis:N`, `pyspin:N`. The examples and devel scripts
take it as `--source`; the default is `config.VIDEO_SOURCE` (or `mouse`).

---

## Emulation and Examples (No Rig Needed)

Everything in this guide can be run on a development PC:

| Rig part | Stand-in | How |
|---|---|---|
| FLIR camera | `SimulatedCamera` (`phonotaxis/simsources.py`): a dark blob drawn in real time, with hardware timestamps on its own clock (other epoch, 20 ppm drift), a frame counter, random transfer delays, and frames skipped if the reader falls behind | `--source synthetic` (moves by itself) or `--source mouse` (follows the mouse over a `VideoWidget`: `video_widget.connect_mouse_source(source)`) |
| Webcam | `SimulatedCamera(clock='host')`: no hardware timestamp or counter, more arrival jitter | `--source synthetic-host` |
| A session | the recording and its sidecar | `--source replay:PATH` |
| Arduino inputs/outputs | `EmulatorWidget` (buttons and output lights) | `HARDWARE_INTERFACE = 'emulator'` |
| Sound card | `NullOutputStream`: the audio callback runs in real time on a silent stream, with a fixed output latency, so steering and the DAC log work | `create_player(backend='null')`, `StreamingSoundPlayer(stream_factory=NullOutputStream)` |

`SimulatedCamera(drop_every=N)` skips frames on purpose, to check the drop counters.

**Examples, one module each:** `examples/pipeline/` (see its README) has an example per
module: capture and timestamps, an inline module, kinematics, zones, thresholds, task logic,
events to the state machine, sound steering, recording and replay. Each states its input and
output and what to look for, runs on any `--source`, and prints a `RESULT` line that
`tests/test_examples.py` checks on the simulated camera. Kinematics and task logic also have
`--offline` modes that run the module on generated data, with no video or Qt at all.

---

## Custom Asynchronous Workers (ResultBus, ProcessWorker)

The pre-chain API is still supported, but **new analysis should be a `Module`** (inline or
with an async connection), so it gets per-step timing, logging, frame alignment and replay.

- `ResultBus` (`phonotaxis/resultbus.py`) is a thread-safe pub/sub channel of `WorkerResult`
  (`timestamp`, `data`, `worker_name`, `frame_id`, `meta`). Subscriptions are
  `ResultRingBuffer`s with a drop-oldest policy (drops counted). The capture worker publishes
  on `'capture'`; the main chain republishes the tracker output on `'contour_tracker'`.
- `SharedBuffer` is a point-to-point buffer from a worker to the coordinator.
- `ProcessWorker(strategy, result_buffer, name, bus, subscribe_to, latest_only, ...)` runs a
  callable `strategy(msg: WorkerResult) -> dict | None` on its own thread;
  `latest_only=True` processes only the newest message (skips counted in
  `drop_counts()['skipped']`).
- `video_thread.add_process_worker(worker)` registers it, before or after `start()`. Its
  displayable results are emitted at display rate.

```python
from phonotaxis.resultbus import SharedBuffer
from phonotaxis.videoworkers import ProcessWorker

worker = ProcessWorker(strategy=lambda msg: {'mean': float(msg.data['frame'].mean())},
                       result_buffer=SharedBuffer(event=video_thread._result_ready_event),
                       name='brightness', bus=video_thread.result_bus,
                       subscribe_to='capture', latest_only=True)
video_thread.add_process_worker(worker)
```

---

## Performance Notes & Tuning

- **Main-chain budget:** keep the inline steps under 70% of the frame interval at p99
  (3.3 ms at 210 fps). The chain warns and names the slow step. Move anything slower to an
  async connection.
- **Kinematics and detectors** cost a few µs per frame; the tracker dominates (about
  0.6–0.8 ms at 1440×1080 on the development PC).
- **Mask caching:** `ContourTracker` caches its mask. Set it once per session; each change
  triggers one recomputation.
- **GIL:** OpenCV and NumPy release the GIL during heavy work, so the threads overlap. Python
  code in the GUI thread still holds the GIL; this is why the event path avoids the GUI
  thread and why the chain shortens the switch interval.
- **Encoders:** `'h264_nvenc'` (NVIDIA, default, falls back to `libx264` if the probe fails),
  `'h264_vaapi'` (Intel/AMD), `'libx264'` (CPU). If the fallback message appears on the rig,
  check the NVIDIA driver.
- **Task queues:** `add_task(capacity=100_000)` holds about 8 minutes at 210 fps; a lag
  warning (`lag_warning_ms`, default 20 ms) appears long before overflow.

---

## Benchmarks, Probes and the Latency Budget

### Benchmark tool

`devel/benchmark_videothread.py` measures throughput and latency without a camera. It
generates an FFV1 test video and replays it through the full pipeline.

```bash
python devel/benchmark_videothread.py --duration 5 --fps 210
python devel/benchmark_videothread.py --duration 5 --fps 210 --record --encoder libx264
python devel/benchmark_videothread.py --video /path/to/session.avi \
    --paradigm locomotion_action_space --fps 210 --record --encoder h264_nvenc
```

It reports captured and processed FPS, drop rates, the main chain's frames processed and
skipped, its budget and mean step times, per-hop latency from the probes, and
`drop_counts()`. `--output-data` writes the frame log as CSV; `--gui-load MS` blocks the GUI
thread for `MS` ms at random intervals (mean 200 ms) to show how a busy GUI affects the
pipeline; `--no-probes` disables the probes.

**Baseline before the main chain** (measured 2026-12-03 on the rig PC; the old pipeline with
the tracker as a `ProcessWorker`; latency = capture → `frame_processed` slot, no recording):

| Configuration | FPS processed | Drop rate | Mean latency | p95 | p99 |
|---|---|---|---|---|---|
| Default pipeline, synthetic 1440×1080 | 209.2 | 0.10% | 1.58 ms | 1.99 ms | 2.57 ms |
| Locomotion paradigm, synthetic 1440×1080 | 206.1 | 0.29% | 2.88 ms | 3.38 ms | 6.87 ms |
| Locomotion paradigm, real 210 FPS rodent video | 208.6 | 0.19% | 3.03 ms | 4.69 ms | 7.67 ms |

These numbers have not yet been re-measured with the main chain, the task thread and the
direct event path; do that on an otherwise idle rig PC.

### Latency probes

`phonotaxis.timing.probes` is a bounded, process-wide record of `(probe, frame_id, now_ns)`
stamps. It is disabled by default (each probe is then one attribute check).

| Probe | Where |
|---|---|
| `arrival` | Capture worker, frame arrival |
| `main.start`, `main.end` | Main chain, start and end of the frame |
| `<worker>.start`, `<worker>.end` | Legacy `ProcessWorker`s |
| `event.<name>` | `EventSink`, when the event is emitted |
| `router` | `EventRouter`, before `post_event` |
| `statemachine.input` | State machine, when it processes the event |
| `sound.play`, `sound.play_returned` | Sound player |
| `emit`, `slot` | Display emit; GUI slot (`via_gui` and legacy paths) |

```python
from phonotaxis.timing import probes, summarize_ms
probes.enable()
# ... run ...
for hop, ms in probes.hops(['arrival', 'main.end', 'event.Goalin', 'statemachine.input']).items():
    print(hop, summarize_ms(ms))
```

### Latency budget

End-to-end latency from a visible change to sound output splits into:

| Term | From → to | How measured |
|---|---|---|
| Camera | photons → frame arrival | LED test (`led_cmd_to_t_capture_ms` with a `HOST` camera); for `CAMERA` clocks, the calibrated bias |
| Main chain | arrival → `main.end` | probes |
| Detector / task | `main.end` → `event.<name>` | probes (inline detectors: same frame; tasks: plus the queue hop) |
| Event delivery | `event.<name>` → `statemachine.input` | probes; with `threaded=True` independent of GUI load |
| Sound | `play()` → sound card output | LED test minus the software terms; the `/soundLog` block times |

`devel/devel_e2e_latency.py --source aravis:0 --led-pin ... --roi x,y,r --path chain
--threaded` measures the whole loop (LED command → tone on the oscilloscope / sound card
input) through the chain and the control thread; `--path legacy` uses the display slot for
comparison.

**Measured before the main chain** (2026-12-05, development PC, synthetic 1440×1080 at
210 fps): arrival → tracker result 1.31 ms mean (p99 2.56 ms); tracker result → display slot
0.25 ms (p99 1.03 ms); with `--gui-load 20` the arrival → slot p99 grew from 3.52 ms to
11.21 ms (max 30.6 ms), and the tracker's own time also grew, because the GUI thread's Python
code holds the GIL. This is the delay the direct event path and the control thread remove;
the new path has not yet been measured on the rig.

---

## Module Reference

| Module | Key exports |
|---|---|
| `phonotaxis.videosource` | `VideoSource`, `CV2VideoSource`, `ReplaySource`, `FrameInfo` |
| `phonotaxis.sources` | `open_source`, `default_source_spec`, `is_replay` |
| `phonotaxis.simsources` | `SimulatedCamera` |
| `phonotaxis.timing` | `now_ns`, `CaptureClock`, `ClockMapper`, `probes`, `summarize_ms` |
| `phonotaxis.pipeline` | `Module`, `FunctionModule`, `MainChain`, `AsyncLatest`, `AsyncLossless`, `Topic`, `FrameLog`, `FramePacket`, `Observation`, `Event`, `TaskOutput`, `EventSink`, `merge_plan_from_log` |
| `phonotaxis.latest` | `LatestValue`, `Latest` |
| `phonotaxis.kinematics` | `Kinematics`, `KinematicsState`, `kinematics_core` |
| `phonotaxis.detectors` | `ZoneDetector`, `ThresholdDetector`, `EdgeDetector`, `ControlMapper` |
| `phonotaxis.task` | `TaskLogic`, `run_task` |
| `phonotaxis.videoworkers` | `CaptureWorker`, `FileCaptureWorker`, `ContourTracker`, `RecordWorker`, `EveryNth`, `CropTransform`, `ProcessWorker` |
| `phonotaxis.videomodule` | `VideoThread`, `EventRouter`, `VideoInterface`, `VideoThreadBlackDetect` |
| `phonotaxis.resultbus` | `WorkerResult`, `ResultBus`, `ResultRingBuffer`, `SharedBuffer` |
| `phonotaxis.controlthread` | `ControlThread` |
| `phonotaxis.soundengine` | `StreamingSoundPlayer`, `PannedTone`, `NullOutputStream` |
| `phonotaxis.gcguard` | `GuiThreadGC`, `install` |

See also:
- [`docs/state_matrix_guide.md`](state_matrix_guide.md): event/transition model
- [`docs/paradigm_guide.md`](paradigm_guide.md): paradigm file structure, task logic
- [`docs/sound_engine_guide.md`](sound_engine_guide.md): streaming sound engine and steering
- [`examples/pipeline/`](../examples/pipeline/README.md): one example per pipeline module
- `examples/`: other runnable demonstrations (`example_video_tracking.py`, `example_initzone_and_ports.py`)
