# phonotaxis documentation

## Where to start

- **See it run without a rig:** [`examples/README.md`](../examples/README.md). The examples
  `ex01` to `ex10` each show one module of the video pipeline on a simulated camera
  (`--source mouse` or `synthetic`).
- **Write a paradigm (a behavioral task):** the [paradigm guide](paradigm_guide.md), then the
  [state matrix guide](state_matrix_guide.md).
- **Look up a module:** the module pages below. Each one gives the module's inputs, what it
  does, its outputs, its parameters, how to use it, and its limits.
- **Look up a variable** (`frame_id`, `t_capture_ns`, `velocity`, a saved column, …): the
  [data reference](data_reference.md).

## Guides

How the pieces fit together, and how to build with them.

| Guide | Covers |
|---|---|
| [Paradigm guide](paradigm_guide.md) | The structure of a paradigm file, its lifecycle, GUI parameters, hardware and video, trials, saving. Start here when writing a task. |
| [State matrix guide](state_matrix_guide.md) | States, transitions, timers, outputs, and the events from video and Arduino inputs. |
| [Video pipeline guide](video_pipeline_guide.md) | How camera frames become events, control values and saved data: threads, connections, timing, performance. |
| [Sound engine guide](sound_engine_guide.md) | The streaming sound player: triggered sounds, sounds steered by the animal, latency. |

## Module pages

One page per component, all with the same sections. Components not yet written up are
described for now in the place given in the last column.

### Video pipeline

| Component | Page | For now, see |
|---|---|---|
| Capture and video sources | [modules/capture.md](modules/capture.md) | |
| Main chain and modules | (to write) | [examples/README.md](../examples/README.md) §2, video pipeline guide "Modules and Connections" |
| Kinematics | (to write) | examples/README.md §3, video pipeline guide "Perception" |
| Detectors: zones, thresholds, control mapper | (to write) | examples/README.md §4, §5, §8; video pipeline guide "Detectors and Control" |
| Task logic | (to write) | examples/README.md §6, video pipeline guide "Task Logic" |
| Events to the state machine | (to write) | examples/README.md §7, video pipeline guide "Events to the State Machine" |
| Recording | (to write) | examples/README.md §9, video pipeline guide "Recording" |
| Replay | (to write) | examples/README.md §10, video pipeline guide "Replay" |
| `VideoThread` (the coordinator) | (to write) | video pipeline guide "VideoThread — The Coordinator" |

### Trial control

| Component | Page | For now, see |
|---|---|---|
| State matrix | (to write) | [State matrix guide](state_matrix_guide.md) |
| State machine and control thread | (to write) | state matrix guide; `phonotaxis/statemachine.py`, `phonotaxis/controlthread.py` |
| Session controller and saving | (to write) | paradigm guide "Data Persistence & HDF5 Saving"; `phonotaxis/controller.py` |

### Hardware

| Component | Page | For now, see |
|---|---|---|
| Arduino inputs and outputs | (to write) | `phonotaxis/arduinomodule.py` |
| Emulator (no rig) | (to write) | `phonotaxis/emulator.py`; video pipeline guide "Emulation and Examples" |
| Sound: `SoundPlayer` and the streaming engine | (to write) | [Sound engine guide](sound_engine_guide.md); `phonotaxis/soundmodule.py` |

### GUI

| Component | Page | For now, see |
|---|---|---|
| Parameters and the paradigm window | (to write) | paradigm guide "Defining GUI Parameters & Widgets"; `phonotaxis/gui.py` |
| Widgets (video, Arduino, session info) | (to write) | `phonotaxis/widgets/` |

## Reference

- [Data reference](data_reference.md): every variable passed between modules or saved:
  clocks and units, `Frame`, `Observation`, `Event`, `TaskOutput`, the frame log, recording
  sidecars, the sound log, drop counters, and the HDF5 file layout.
- **Docstrings:** every module and class in `phonotaxis/` documents its arguments and
  behaviour, e.g. `python -c "import phonotaxis.kinematics as m; help(m)"`.
