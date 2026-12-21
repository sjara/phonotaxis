## Summary

Makes `RecordWorker` start and stop recordings at exact capture times, and makes encoder fallback reliable. This is the base of the video refactor stack.

## Changes

- **Recording sessions by capture time.** Each `start_recording` defines a session. A frame is written to the session whose `[t_start, t_stop]` window contains its capture time:
  - frames still queued from before `start_recording` are excluded;
  - frames captured before `stop_recording` are still written.

  A second `start_recording` always begins a new file.
- **ffmpeg runs only on the record thread.** It is opened, written and closed there. Queued frames are flushed on shutdown.
- **Encoder probe.** The requested encoder is tested once per process with a short null encode. If it can't be opened (e.g. `h264_nvenc` without an NVIDIA driver), the worker falls back to `libx264` with one message.
- **Write errors.** A failed write aborts that file with one error instead of one error per frame.
- **Smaller fixes.** The recorder section of `docs/video_pipeline_guide.md` and the benchmark table are updated, and the `--record` help string is fixed.

## Testing

- New `tests/test_recordworker.py`.
- Full suite: **216 passed**.

## Stack

Base: `main`. Next in the stack: `video/1-frame-timing`.


🤖 Generated with [Claude Code](https://claude.com/claude-code)
