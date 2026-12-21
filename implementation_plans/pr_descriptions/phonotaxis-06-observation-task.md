## Summary

Separates **perception** (framework, the same for every paradigm) from **task logic** (paradigm rules). The main chain now produces one `Observation` per frame. Paradigm rules run as a `TaskLogic` on every observation, in order, on their own thread, and emit named events. This removes the per-paradigm copies of the kinematics and the event latches that lived in the GUI thread. This is branch 3 of the connection-model plan; the rationale is in `perception_task_separation_recommendation.md`.

## Changes

- **New data types in `pipeline`:** `Observation`, `Event` and `TaskOutput`.
  - `Topic.subscribe_callback`.
  - `EventSink`: logs every event and passes it to listeners.
  - `MainChain.add` is safe while running. A bad parameter update warns instead of stopping the chain. The frame log records an event count per frame.
- **New `phonotaxis/kinematics.py`:** a shared `Kinematics` module, extracted from the ptparadigms processors without their task rules.
  - `dt` comes from capture times by default (`dt_mode='timestamp'`), which is required for the FLIR cameras' fluctuating frame interval. `'nominal'` (`frame_id` gaps × 1/fps) is kept as an option.
  - Velocities are computed over the time since the last tracked sample.
  - The numeric core uses Numba (`nogil`) when installed and plain Python otherwise. Numba stays optional.
- **New `phonotaxis/detectors.py`:**
  - `EdgeDetector`: dwell times in capture time, and re-arming.
  - `ZoneDetector`.
  - `ThresholdDetector`: ranges and hysteresis.
  - `ControlMapper`: a linear or table mapping, including target distance and bearing, written to a `LatestValue`.
- **New `phonotaxis/task.py`: `TaskLogic`.**
  - `step`, plus `declare_events` to build the `StateMatrix` inputs.
  - Thread-safe commands, applied at frame boundaries and logged with the `frame_id` they took effect from.
  - Outputs don't depend on how observations are batched.
- **`VideoThread`:**
  - `kinematics` runs inline after the tracker; observations are published on an `observations` topic.
  - `add_task` runs a task async-lossless, with a per-task log.
  - New signals: `event_emitted` and `task_updated` (display rate).
  - `tracker_center` (a `LatestValue`) and `add_recorder`.
  - Events, task logs and command logs are saved under `/videoTracking`.
- **`EventRouter`** maps event names to `StateMatrix` indices and forwards events to the state machine through the GUI thread. The next PR makes this bypass the GUI.
- **`VideoInterface`** keeps its API, but its zones are now evaluated in the main chain on every frame, and re-armed when the state machine starts.
- **Recorder `select`/`transform`:**
  - `EveryNth`: selects by `frame_id`, and counts drops only among the selected frames.
  - `CropTransform`: crops the raw image to a fixed size; the crop box is saved in the sidecar.
- **`Observation.wall_time`** keeps the saved `timestamps` columns comparable with older data.
- **`devel_e2e_latency.py`:** `--path chain|legacy`.

## Behaviour changes

- Zone events fire on the frame where the change happens, not at display rate.
- Kinematics fixes compared with the old ptparadigms processors:
  - `dt` across untracked frames;
  - the 0.01 px heading threshold, now 0.1 px;
  - no 10,000-row ring buffer.

## Testing

- New `tests/test_observation_task.py`:
  - kinematics at a constant rate, with a jittered host clock, and across dropped and untracked frames; smoothing, reset and the wrapping of axial angles;
  - zones (including one-frame visits and untracked frames), dwell in capture time, re-arming, threshold hysteresis and bands, `ControlMapper`;
  - task points in capture time, batch independence, and commands applied at frame boundaries and logged;
  - `EventSink` and `Topic` callbacks;
  - a `VideoThread` run with zones, a task and saved logs, and `VideoInterface` with and without a video thread;
  - `EveryNth` alignment after drops, and crop recording.
- Full suite: **301 passed**.
- Both ptparadigms paradigms (locomotion, clickbait) ran end to end offscreen on a synthetic video with the emulator.

## Stack

Base: `video/2-main-chain`. Companion PR: ptparadigms `video/3-observation-task`; merge them together. Next in the stack: `video/4-outputs`.


🤖 Generated with [Claude Code](https://claude.com/claude-code)
