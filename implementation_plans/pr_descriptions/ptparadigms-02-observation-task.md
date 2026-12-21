## Summary

Ports the locomotion paradigm to the shared perception and task-logic layers in phonotaxis.
- Its kinematics now come from phonotaxis' `Kinematics` module.
- Its rule (contingency, points, goal) becomes a `LocomotionTask`.
- `Goalin` reaches the state machine through an `EventRouter`, instead of a latch in the GUI thread.

This is the companion of phonotaxis `video/3-observation-task`, which it needs.

## Changes

- **New `locomotion_task.py`: `LocomotionTask`.**
  - The contingency is a `ThresholdDetector`: velocity at or above the threshold, and angular velocity within range.
  - Points grow and shrink over capture time; the step between frames is capped by `max_frame_dt`.
  - `Goalin` is emitted once per trial, by the task.
  - Commands: `reset(trial)` and `set_params(...)`.
  - Saves the `locomotion` group with the same columns as before, plus `frame_id` and `t_capture_ns`. `timestamps` is still wall time.
- **`locomotion_processor.py` removed.** Its kinematics are now phonotaxis' shared module.
- **`locomotion_action_space.py`:**
  - the task runs async-lossless on every observation;
  - `Goalin` goes through `EventRouter(video_thread, ['Goal'])`;
  - the GUI only displays (plot, point ticks, messages, via `task_updated`), and there is no more `get_latest_state` polling;
  - each trial resets the kinematics and sends `reset`/`set_params` commands.

## Behaviour changes

- `Goalin` fires on the frame where points reach the threshold, not at the next display refresh.
- Kinematics give the same numbers as the old processor on the same frames, up to rounding capture times to whole nanoseconds (relative difference about 1e-8).

## Testing

- An equivalence test compares `LocomotionTask` plus `Kinematics` with the old `LocomotionProcessor` on the same input (`rtol=1e-6`), alongside unit tests for the task. These tests are in `tests/`, which is currently excluded by `.gitignore`, so they are **not part of this PR**.
- The paradigm ran end to end offscreen on a synthetic video with the emulator: `Goalin` reached the state machine, every observation was logged, and no frames were dropped.

**Not included:** the clickbait paradigm port (`clickbait_task.py`, `clickbait_loco_timeout.py`) is done but also excluded by `.gitignore`.

## Stack

Base: `video/1-frame-timing`. Merge together with phonotaxis `video/3-observation-task`. Next in the stack: `video/4-outputs`.


🤖 Generated with [Claude Code](https://claude.com/claude-code)
