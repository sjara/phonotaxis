## Summary

Replaces the tracker's worker thread with a **main chain**: one thread that runs the per-frame steps in order, times each one and logs every frame. Steps are **modules** (pure computations), and **connections** decide which thread a module runs on and how its output lines up with frames. The GUI now only receives a 60 Hz display snapshot. This is branch 2 of the connection-model plan.

## Changes

- **New `phonotaxis/pipeline.py`:**
  - `Module` / `FunctionModule`.
  - `Topic`, with latest-only and lossless subscriptions.
  - `AsyncLatest`: works on the newest input only. Its output is a `LatestValue`, with optional history for replay.
  - `AsyncLossless`: processes every input, in order, in batches. It reports lag and backlog; queue overflow is an error.
  - `ForkJoin`: reserved, raises `NotImplementedError`.
  - `MainChain`:
    - takes the newest frame live, or every frame in order for replay;
    - times each step and checks a budget (70% of the frame interval, at p99), with a warning naming the slow step;
    - isolates errors to the failing frame;
    - applies parameter updates between frames;
    - offers `read_latest`, with the alignment logged and replay merge plans.
  - `FrameLog`: one row per processed frame, written by a writer thread into chunked NumPy columns, with an h5 save. Plus `merge_plan_from_log`.
- **New `phonotaxis/modules.py`:** `Tracker` wraps `ContourTracker` as an inline module and adds `area` and `crop_center`.
- **`VideoThread` becomes a coordinator.** It owns capture, the main chain, the recorder, the frame log and any extra `ProcessWorker`s.
  - A display loop emits the newest frame at `display_fps` (default 60 Hz). The Qt queue can't build a backlog, and the pipeline never waits for the GUI.
  - Setters go through `chain.update`.
  - Tracking data and `/videoTracking` come from the frame log, which is also saved in full as `/videoTracking/frameLog`.
  - The per-frame dict histories of the old drain loop are removed.
- **Replay.** `ReplaySource` plus `FileCaptureWorker` reuse the frame IDs and capture times from a recording's sidecar. `devel/replay_session.py` replays a recording headless.
- **Benchmark** reports main-chain statistics and writes the frame log as CSV.
- **Merges `audio/streaming-engine`,** for `LatestValue`.

## Behaviour changes

`frame_processed` now fires at display rate (60 Hz), not camera rate. Code that detected events in that slot can miss short events; this PR's descendants move event detection into the pipeline.

## Testing

- New `tests/test_pipeline.py`, covering ordering, budget, errors, parameter updates, both async connections, the frame log, and replay determinism.
- Full suite: **276 passed**.

## Stack

Base: `video/1-frame-timing`. The diff includes the audio commit until `audio/streaming-engine` is merged. Next in the stack: `video/3-observation-task`.


🤖 Generated with [Claude Code](https://claude.com/claude-code)
