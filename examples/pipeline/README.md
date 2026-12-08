# Pipeline examples: one module at a time

Each example shows **one** module of the video pipeline: what goes in, what comes out, and
what to look for, so a problem can be traced to the module that causes it. They build on
each other in order, but each runs on its own.

| # | Example | Module | Input → output |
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

## Running without a rig (emulation)

Every example takes `--source`, so the same script runs on any camera:

| `--source` | What it is |
|---|---|
| `mouse` (default) | Simulated camera: a dark blob follows the mouse over the video. Hardware timestamps and frame counter, like the FLIR camera |
| `synthetic` | Simulated camera: the blob moves on a figure eight by itself (`synthetic:circle`, `synthetic:still`) |
| `synthetic-host` | Simulated webcam: no hardware timestamps, no frame counter, more arrival jitter |
| `cv2:0` | A webcam (OpenCV) |
| `file:PATH` | A video file, played at its frame rate |
| `replay:PATH` | A recording with its sidecar: original frame IDs and capture times |
| `aravis:0`, `pyspin:0` | The rig's FLIR camera (needs `ptparadigms/custom_videosources.py`) |

The default is `config.VIDEO_SOURCE` if set, otherwise `mouse`. Set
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

## Running them

```bash
cd examples/pipeline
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
