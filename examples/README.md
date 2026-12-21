# Examples

## Video pipeline examples: one module at a time

Each example shows **one** module of the video pipeline: what goes in, what comes out, and
what to look for, so a problem can be traced to the module that causes it. They build on
each other in order, but each runs on its own.

| # | Example | Module | What the example shows |
|---|---|---|---|
| 1 | `ex01_capture_timestamps.py` | capture worker + `VideoSource` | camera → frames with `frame_id`, `t_capture_ns`, clock source; drop counters; reported vs measured frame rate |
| 2 | `ex02_main_chain_module.py` | `MainChain`, writing a `Module` | `FramePacket` → module output, logged and timed per frame; time budget |
| 3 | `ex03_kinematics.py` | `Kinematics` | centroid + capture time → `Observation` (velocity, heading, ...). `--offline`: no video |
| 4 | `ex04_zone_events.py` | `ZoneDetector` | `Observation` → `{zone}in` / `{zone}out` events, dwell time |
| 5 | `ex05_threshold_detector.py` | `ThresholdDetector` | `Observation` → level + events, hysteresis |
| 6 | `ex06_task_logic.py` | `TaskLogic` | every `Observation` → `TaskOutput` (events, vars); commands. `--offline`: no video |
| 7 | `ex07_events_to_state_machine.py` | `EventRouter`/`VideoInterface`, `StateMachine`, `ControlThread` | events → state transitions, with latency from frame capture |
| 8 | `ex08_sound_steering.py` | `ControlMapper`, `StreamingSoundPlayer` | `Observation` → sound parameter in every audio block |
| 9 | `ex09_recording.py` | `RecordWorker`, `EveryNth`, `CropTransform`, `set_tracking_fps` | raw frames → videos + `.frames.csv` sidecars; tracking slower than the camera |
| 10 | `ex10_replay.py` | `ReplaySource` | recording → the same pipeline outputs, deterministic (no window) |

Each script's docstring (`python ex0N_... .py --help`) explains the module and what to look
for. The key bindings are listed in the window.

### What each module does

The full documentation of each module, with its parameters, usage and limits, is moving to
the module pages in [`docs/modules/`](../docs/README.md#module-pages); module 1 is already
there ([capture](../docs/modules/capture.md)). Variables are defined in the
[data reference](../docs/data_reference.md).

These sections describe each module in general, as any paradigm uses it, not only as the
example uses it. Names such as `roi_brightness`, `Portin`, `fastin` or `distance` come from
the examples and are given only as illustrations.

#### 1. `CaptureWorker` and `VideoSource` (`phonotaxis/videoworkers.py`, `phonotaxis/videosource.py`, `phonotaxis/sources.py`)
- **Input:**
  - raw images from a camera, webcam, video file or simulated camera;
  - the camera's frame counter and hardware timestamp, when the camera has them.
- **What it does:**
  - reads frames on its own thread, as fast as the source delivers them;
  - numbers every frame it receives: `frame_id` 0, 1, 2, …;
  - gives each frame a capture time `t_capture_ns` on the `time.perf_counter_ns()` clock:
    - the camera's hardware timestamp, converted to that clock, when the camera has one;
    - otherwise the arrival time, minus `config.CAMERA_LATENCY_OFFSET_MS`;
  - counts camera drops: gaps in the camera's own frame counter;
  - publishes each frame to its consumers (main chain, recorders), so that none of them
    can slow capture down.
- **Output:** one message per frame:
  - the image: the raw pixels, unchanged;
  - `frame_id`: the frame's number in this session (0, 1, 2, …). It counts frames that
    reached phonotaxis, so a frame the camera dropped doesn't get one. Every later stage
    uses it to refer to the frame;
  - `camera_frame_id`: the camera's own frame counter, or -1 if the camera has none. A jump
    of more than 1 means the camera dropped frames;
  - `hw_timestamp_ns`: the camera's raw hardware timestamp, on the camera's own clock
    (empty if it has none);
  - `t_capture_ns`: when the frame was captured, in ns on the `perf_counter_ns()` clock.
    That clock starts at an arbitrary point, so only differences and comparisons with other
    times in the same run mean something;
  - `t_capture_source`: where `t_capture_ns` came from: 0 CAMERA (hardware timestamp),
    1 HOST (arrival time), 2 FILE (frame number ÷ file fps), 3 SIDECAR (copied from a
    recording);
  - `t_arrival_ns`: when the frame reached the computer, on the same clock. Minus
    `t_capture_ns`, this is the transfer delay;
  - the camera drop count: frames the camera produced but never delivered (gaps in
    `camera_frame_id`; unknown if the camera has no frame counter). The other drop counts
    belong to later stages (main chain, recorders, frame log);
    `VideoThread.drop_counts()` collects them all.

#### 2. `MainChain` and `Module` (`phonotaxis/pipeline.py`)
- **Input:** captured frames, from a small buffer that keeps only the newest.
- **What it does:**
  - on its own thread, takes the newest frame:
    - live, frames it could not keep up with are skipped and counted, never queued;
    - in replay, every frame is processed;
  - runs its modules in order on that frame: the tracker, then `Kinematics`, then any
    module added with `add_module()`;
  - each module's `step(packet)` reads the frame and the outputs of earlier modules;
  - times every step and warns when a frame takes longer than 70% of the frame interval
    (p99);
  - applies parameter changes (`update_module`) between frames.
- **Output:**
  - a `FramePacket` per frame, passed from module to module:
    - `frame`: the captured frame and its IDs and clocks, as above;
    - `results`: each module's output, by module name (read with `packet.get(name)`);
    - `timings`: when each module's step started and ended;
    - `events`: the events emitted on this frame;
  - one row per frame in the frame log, saved with the session:
    - the frame's IDs and clocks;
    - `dur_us.<module>`: how long each step took, in µs;
    - the tracker's output and each module's `log_fields`, e.g. `roi_brightness.mean`;
  - the drop counter `main_chain`: frames skipped because the chain was still busy.

#### 3. `Kinematics` (`phonotaxis/kinematics.py`)
- **Input:**
  - the tracker's centroid, orientation and area for each frame;
  - the frame's capture time.
- **What it does:**
  - computes velocity, heading and angular velocity from consecutive tracked samples;
  - smooths them with a moving average over `smoothing_window` samples;
  - uses the real time between captures (`dt_mode='timestamp'`), so irregular intervals
    and dropped frames don't distort speeds;
  - on frames where nothing is tracked, marks the frame invalid and keeps its history
    across the gap.
- **Output:** one `Observation` per frame:
  - `x`, `y`: the centroid of the animal in pixels (-1 when nothing was tracked);
  - `orientation`: the angle of the body axis from the tracker, in radians. It is an axis,
    so it doesn't say which end is the head;
  - `area`: the area of the tracked blob in pixels;
  - `velocity`: speed in px/s, the distance between smoothed positions divided by the time
    between their captures;
  - `heading`: the direction of movement in radians (`atan2(dy, dx)` in image coordinates).
    Unlike `orientation`, it comes from where the animal moved, not its body shape;
  - `angular_velocity`: how fast the orientation turns, in rad/s (absolute value);
  - `dt`: seconds since the previous tracked frame, the time step used for the velocities
    (NaN if there is none);
  - `valid`: False when nothing was tracked on this frame (velocities are then 0);
  - `frame_id`, `t_capture_ns`, `t_capture_source`: the frame it describes and its capture
    time, as from the capture worker;
  - `wall_time`: the frame's wall-clock time (`time.time()`, at arrival), for matching with
    data recorded on other systems.

#### 4. `ZoneDetector` (`phonotaxis/detectors.py`)
- **Input:**
  - the `Observation` of each frame (`x`, `y`, `valid`, capture time);
  - a set of circular or rectangular zones.
- **What it does:**
  - checks on every frame whether the centroid is inside each zone;
  - counts frames with nothing tracked as outside every zone;
  - with `min_dwell_s` > 0, emits an edge only once the animal has stayed inside (or
    outside) that long, measured in capture time;
  - `rearm()` forgets the current state, so an animal already inside gives a new `in`.
- **Output:** an `Event` each time the animal enters or leaves a zone:
  - `name`: `{zone}in` on entry, `{zone}out` on exit, e.g. `Portin`;
  - `frame_id`, `t_capture_ns`: the frame on which the event was emitted. With a dwell
    time, that is the frame that completed the dwell, not the crossing;
  - `t_onset_ns`: the capture time of the frame where the animal actually crossed.
    `t_capture_ns − t_onset_ns` is the dwell;
  - `source`: the name of the module that emitted it.

#### 5. `ThresholdDetector` (`phonotaxis/detectors.py`)
- **Input:**
  - the `Observation` of each frame;
  - ranges for one or more of its variables, e.g. `{'velocity': (100, None)}`.
- **What it does:**
  - the condition holds when every listed variable is inside its range;
  - once it holds, widens each range by the hysteresis, so noise near the threshold doesn't
    produce bursts of events;
  - can also require a minimum dwell time, like the zone detector.
- **Output:**
  - `.active`: True while the condition holds, after hysteresis and dwell. This is the
    level to use;
  - `.raw`: whether the condition held on the last frame alone, without hysteresis or dwell;
  - `{name}in` / `{name}out` events, e.g. `fastin` / `fastout`, when `.active` turns on /
    off. They have the same fields as zone events (`frame_id`, `t_capture_ns`,
    `t_onset_ns`).

#### 6. `TaskLogic` (`phonotaxis/task.py`)
- **Input:**
  - every `Observation`, in order, none skipped;
  - commands from the paradigm or controller, such as `reset` or `set_goal`.
- **What it does:**
  - runs the paradigm's rule (`step(obs)`) on its own thread: contingencies, points, goals,
    targets;
  - uses only capture time, never the wall clock or the GUI, so the same observations
    always give the same outputs;
  - applies commands between observations;
  - can be run without video (`run_task()`) for testing.
- **Output:** one `TaskOutput` per observation:
  - `frame_id`, `t_capture_ns`: the frame of the observation it answers;
  - `events`: the task's events on this observation, e.g. `Goalin` when the goal is
    reached. They are sent to the event sink and on to the state machine;
  - `vars`: the task's state, named by the paradigm (e.g. `distance`, `goal`, `trial`).
    One row per observation is saved in the task log and can be plotted;
  - `control`: continuous values for outputs such as sound, e.g. `{'azimuth': 0.3}`;
  - `command_log`: each command received, with the `frame_id` of the first observation it
    applied to.

#### 7. `EventRouter` / `VideoInterface`, `StateMachine`, `ControlThread` (`phonotaxis/videomodule.py`, `phonotaxis/statemachine.py`, `phonotaxis/controlthread.py`)
- **Input:**
  - events from detectors and task logic, e.g. `Portin`;
  - inputs from the Arduino or the emulator window.
- **What it does:**
  - the router numbers the events by the `StateMatrix` convention: video inputs first, then
    Arduino inputs;
  - posts each event to the state machine directly from the pipeline thread that produced
    it, with its frame's capture time, so the GUI thread is never in the way;
  - forwards events only while the state machine is running, and re-arms the zones when it
    starts;
  - with a `ControlThread`, the state machine and its timers run on their own thread, so a
    busy GUI can't delay transitions.
- **Output:**
  - state transitions: the state machine moves to the next state, as the state matrix
    says for that event;
  - outputs: the digital outputs and integer output codes of the new state, e.g. LED on,
    or a sound ID;
  - the controller's event log: each event's number, the time it was processed, and its
    source time (`source_timestamp`, saved with the session). The source time is the capture time of the frame it came from, or -1 for
    events with no frame, such as an Arduino input;
  - latency: processing time − source time, i.e. how long the event took from the camera to
    the state machine.

#### 8. `ControlMapper` and `StreamingSoundPlayer` (`phonotaxis/detectors.py`, `phonotaxis/soundengine.py`)
- **Input:**
  - the `Observation` of each frame, e.g. its `x` position;
  - a mapping from that variable to a sound parameter, linear or by table.
- **What it does:**
  - the mapper turns the variable into a parameter, such as the tone's azimuth;
  - it writes the parameter to a `LatestValue` on the pipeline thread, with the frame's
    `frame_id` and capture time;
  - the audio callback reads the newest value in every audio block and ramps the sound to
    it, so there are no clicks;
  - values older than `max_age_s` (nothing tracked) fade the sound out; it fades back in
    when values return.
- **Output:**
  - the mapper's value, e.g. `{'azimuth': -0.4}`, written to the `LatestValue` with its
    `frame_id` and `t_capture_ns`. Nothing is written on frames with nothing tracked;
  - sound whose parameter follows the animal, updated in every audio block;
  - the DAC log, one row per audio block:
    - `block`: the block number;
    - `t_callback_ns`: when the audio callback ran, on the `perf_counter_ns()` clock;
    - `dac_ns`: estimated time the block's first sample reaches the sound card output;
    - `frame_id`: the frame whose value was used (-1 if none);
    - `value_age_ns`: how old that value was when the block was computed;
    - `steer_gain`: the steered sound's gain (0 when faded out);
    - `n_started`, `first_sound_id`, `first_request_ns`: triggered sounds started in this
      block, and when the first was requested;
    - `underflow`: True if the sound card ran out of samples;
  - `dac_ns − t_capture_ns` of the frame used gives the latency from capture to sound.

#### 9. `RecordWorker`, `EveryNth`, `CropTransform` (`phonotaxis/videoworkers.py`)
- **Input:** the raw captured frames, before any processing, through a queue holding 2 s of
  frames.
- **What it does:**
  - on its own thread, writes frames to a video file with ffmpeg (h264_nvenc if available,
    else libx264);
  - writes only frames captured between `start_recording` and `stop_recording`;
  - `EveryNth(k)` keeps only frames with `frame_id % k == 0`, so a drop doesn't shift the
    grid;
  - `CropTransform` cuts a fixed-size box around the tracked centroid from each frame;
  - counts frames lost before writing (queue overflow).
- **Output:**
  - a video file (`.mp4`, H.264);
  - a sidecar `<video>.frames.csv`, one row per written frame, in the order of the video's
    frames:
    - `frame_id`, `camera_frame_id`, `t_capture_ns`, `t_capture_source`, `t_arrival_ns`,
      `hw_timestamp_ns`: as from the capture worker. They tie each video frame to the frame
      log, Observations and events of the same `frame_id`;
    - `wall_time`: the frame's wall-clock arrival time (`time.time()`);
    - for a cropped video, `crop_x`, `crop_y`, `crop_w`, `crop_h`: the crop box in the
      full image, and `crop_center_frame_id`: the tracked frame whose centroid placed the
      box (-1 if none yet);
  - the drop counter `recorder`: frames lost before writing. They also show up as gaps in
    the sidecar's `frame_id` (beyond those expected from `EveryNth`).

#### 10. `ReplaySource` (`phonotaxis/videosource.py`, used with `VideoThread(replay=True)`)
- **Input:** a recorded video and its `.frames.csv` sidecar.
- **What it does:**
  - feeds every frame through the same pipeline as a live camera;
  - gives each frame its original `frame_id` and capture time from the sidecar;
  - processes every frame in order, as fast as possible.
- **Output:**
  - frames with the same fields as the capture worker's. `frame_id`, `camera_frame_id` and
    `t_capture_ns` are copied from the sidecar, and `t_capture_source` is 3 (SIDECAR);
  - the same downstream outputs as live: frame log, `Observation`s, events, `TaskOutput`s.
    They use the original `frame_id`s, so they can be compared row by row with the live
    session;
  - identical results on every replay, which lets you re-run detectors or task logic
    offline on recorded sessions, e.g. with new thresholds.

### Running without a rig (emulation)

Every example takes `--source`, so the same script runs on any camera:

| `--source` | What it is |
|---|---|
| `mouse` | Simulated camera: a dark blob follows the mouse over the video. Hardware timestamps and frame counter, like the FLIR camera |
| `synthetic` | Simulated camera: the blob moves on a figure eight by itself (`synthetic:circle`, `synthetic:still`) |
| `synthetic-host` | Simulated webcam: no hardware timestamps, no frame counter, more arrival jitter |
| `cv2:0` | A webcam (OpenCV) |
| `file:PATH` | A video file, played at its frame rate |
| `replay:PATH` | A recording with its sidecar: original frame IDs and capture times |
| `aravis:0`, `pyspin:0` | The rig's FLIR camera (needs `ptparadigms/custom_videosources.py`) |

The default is `config.VIDEO_SOURCE`: `cv2:0`, the system's default camera, in a new
`config.py` made from the template. Without that setting, it is `mouse`. Set
`VIDEO_SOURCE = 'aravis:0'` in the rig's `config.py` and the examples use the camera.

Other emulation pieces:
- **Arduino inputs and outputs**: the emulator window (`HARDWARE_INTERFACE = 'emulator'`),
  used by example 7.
- **Sound**: `--sound null` in example 8 runs the streaming engine on a silent stream
  (`soundengine.NullOutputStream`, or `soundmodule.create_player(backend='null')`), with the
  same timing and DAC log.
- **Any paradigm** can use the mouse camera:
  `video_widget.connect_mouse_source(source)` with
  `source = phonotaxis.sources.open_source('mouse')`.

### Running them

```bash
cd examples
python ex01_capture_timestamps.py                      # mouse camera
python ex01_capture_timestamps.py --source aravis:0 --fps 210
python ex03_kinematics.py --offline                    # no video at all
python ex07_events_to_state_machine.py --source synthetic --threaded
python ex10_replay.py
```

`--duration S` closes an example after `S` seconds. On exit each example prints a
`RESULT {...}` line with its key numbers. `tests/test_examples.py` runs all of them headless
on the simulated camera and checks those numbers, so the examples keep working as the code
changes.

`common.py` holds only the shared plumbing (options, window, keys); the module being shown
is always in the example itself.

## Older examples (`old_*.py`)

These examples came before the video pipeline examples above. Some need the rig's hardware
(camera, Arduino, sound card) unless `config.py` selects the emulator.

Core modules:
1. `old_example_gui_minimal.py`: tests the Qt installation. You should see a window with
   minimal text on it.
2. `old_example_video_tracking.py`: video and object tracking. You should see a window with
   b/w video from your camera and a red dot tracking a black object.
3. `old_example_arduino_analog_inputs.py`: plot the Arduino analog inputs.
4. `old_example_arduino_control_widget.py`: monitor whether Arduino analog inputs cross
   threshold and control Arduino digital outputs.
5. `old_example_statematrix.py`: how to create a state matrix.
6. `old_example_alsa_sound.py`: play a sound with a selectable backend (`alsa` or
   `portaudio`).

Loading data:
1. `old_example_load_data.py`: load an HDF5 data file created by phonotaxis.
2. `old_example_load_video_tracking.py`: load and plot centroid data from an HDF5 file.
3. `old_example_read_video_frame.py`: read and display the first video frame using OpenCV.

Small tasks:
* `old_example_initzone_and_ports.py`: a task using the video initiation zone and water
  delivery. It saves the data (including video tracking) to an HDF5 file.
* `old_example_water_on_poke.py`: water reward and sound playback triggered by a poke on
  either port.
* `old_example_sound_on_roi.py`: a sound is presented when an object enters the initiation
  zone; the user indicates with arrow keys whether it came from the left or right.
