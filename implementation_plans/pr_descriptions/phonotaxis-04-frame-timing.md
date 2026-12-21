## Summary

Gives every video frame an identity and a trustworthy capture time, and counts every frame lost along the pipeline. This is branch 1 of the connection-model plan (`implementation_plans/connection_model_implementation_plan.md`). Without it, an event or a recorded frame can't be traced back to the moment it was captured.

## Changes

- **`phonotaxis/timing.py`:**
  - `now_ns()`: the `perf_counter` clock used throughout.
  - `CaptureClock` codes, saying where a capture time came from: `CAMERA`, `HOST`, `FILE` or `SIDECAR`.
  - `ClockMapper`: maps the camera clock to the host clock, using the minimum of arrival − hw over a sliding window of about 2 s (follows drift).
  - `CaptureTimer`: validates hardware timestamps frame by frame. A bad value falls back to host time, with one warning and a counter.
  - `FileClock`, and bounded `LatencyProbes`.
- **`VideoSource.read_frame()`** returns a `FrameInfo` (image, arrival time, optional hardware timestamp and camera frame ID). The default implementation wraps `read()`, so existing sources need no changes.
- **`WorkerResult` gains `frame_id` and `meta`.** Capture workers number frames and attach `t_capture_ns`, `t_capture_source`, `t_arrival_ns`, `hw_timestamp_ns` and `camera_frame_id`. `ProcessWorker` passes them on.
- **Drop counters, reported by `VideoThread.drop_counts()`:**
  - gaps in the camera's frame counter;
  - ring-buffer overwrites;
  - frames skipped by `latest_only` workers;
  - gaps in the recorder's `frame_id`s.
- **Recorder sidecar.** `RecordWorker` writes `<video>.frames.csv`, one row per written frame, and warns about drops. Its default queue is now 420 frames (2 s at 210 fps).
- **Saved data.** `/videoTracking` gains `frame_id`, `t_capture_ns` and `t_capture_source`. Existing datasets are unchanged.
- **Latency probes** at frame arrival, worker start/end, display emit and slot, state-machine input and sound play. The benchmark reports per-hop latency and gains `--gui-load`.
- **devel scripts:** `devel_timestamp_quality.py`, `devel_e2e_latency.py` (LED → sound) and `devel_sources.py`.
- **Config:** new `CAMERA_LATENCY_OFFSET_MS`.
- **Docs:** frame IDs, clocks, drops and a latency budget.
- **Includes the `camera_control` branch** (merge `bcf9b2f`, commit `b534df8` "videosource camera control"). It is not on `main` yet: merge `camera_control` first, or review it here.

## Measurements

- **Rig FLIR Blackfly S via Aravis**, 210 fps:
  - every frame gets a `CAMERA` timestamp;
  - frame interval from hardware timestamps: 4.765 ms, SD < 0.001 ms;
  - from host arrival times: SD 0.063 ms.
- **Busy GUI** (development PC): with the GUI thread loaded, the arrival → GUI slot p99 grows from 3.5 ms to 11.2 ms. Later branches take events off that path.

## Testing

- New `tests/test_timing.py`; additions to `tests/test_videothread.py`.
- Full suite: **240 passed**.

**Not yet run on hardware:** the LED end-to-end test (`devel_e2e_latency.py`), and PySpin timestamps.

## Stack

Base: `video/recorder-sessions`. Companion PR: ptparadigms `video/1-frame-timing` (hardware timestamps from the Aravis and PySpin sources). Next in the stack: `video/2-main-chain`.


🤖 Generated with [Claude Code](https://claude.com/claude-code)
