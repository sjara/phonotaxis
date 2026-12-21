## Summary

Two problems seen on the rig:

1. **The pipeline used the requested frame rate, not the delivered one.** Asked for 210 fps with a 20 ms exposure, the FLIR camera delivers 49.6 fps but reports 209.9. The chain's time budget and the recording frame rate (`ffmpeg -r`) were then wrong by 4×.
2. **The display became laggy once a session started.** The video and plots were smooth before Start and lagged afterwards, by up to 0.4 s. The pipeline kept up, processing every frame; the GUI thread was blocked.

## Changes

**Measured frame rate**
- `FrameRateMeter` / `CaptureWorker.measured_fps` measure the delivered rate from capture times. They count camera frame-counter steps, so drops don't lower the rate.
- About 1 s after the start, `VideoThread.fps` switches from the reported rate to the measured rate. The chain budget, the recording fps and `Kinematics(dt_mode='nominal')` follow it.
- `VideoThread.reported_fps` keeps the reported value. A mismatch of more than 3% prints a warning and emits `fps_measured(measured, reported)`.
- `SimulatedCamera(reported_fps=...)` emulates the FLIR behaviour. Example 1 shows reported, measured and in-use fps (`--fps 50 --report-fps 210`).

**GUI thread**
- `start_recording()` no longer runs the ffmpeg encoder test (~0.4 s) on the caller's thread. The test runs in the background when the recorder is created, and the encoder is resolved on the record thread.
- `SoundPlayer.play()` plays on its own thread. Before, it opened a PortAudio stream on the GUI thread for every sound, e.g. every point tick.
- The display loop emits the next `frame_processed` / `task_updated` only after the GUI thread has received the previous one (`_DisplayAck`). A GUI stall no longer leaves a queue of stale frames.

## Measurements

Locomotion paradigm, 1440×1080:

| | Display lag after Start, p95 / max | Longest GUI-thread stall |
|---|---|---|
| Before (simulated 66 fps) | 195 / 435 ms | 450 ms |
| After (simulated 66 fps) | 16 / 20 ms | 26 ms |
| After (real camera, 210 fps) | 7 / 19 ms | 30 ms |

## Tests

- New `tests/test_rate_and_stalls.py` covers:
  - the meter with drops and without a counter;
  - `VideoThread` following the measured rate, including the recording fps;
  - no warning when the rates agree;
  - a slow GUI slot getting fresh frames;
  - `SoundPlayer.play` not blocking.
- Without the display hand-off, the slow-slot test does not finish.
- Updated the recorder test. Added a `test_examples` case for the rate-limited camera.
- 341 tests pass.

Stacked on `examples/pipeline-modules`.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
