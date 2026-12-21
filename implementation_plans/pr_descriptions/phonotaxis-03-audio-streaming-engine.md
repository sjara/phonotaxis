## Summary

Adds `StreamingSoundPlayer`, a new sound backend that keeps one output stream open for the whole session. It plays the existing triggered sounds and adds a "steered" sound whose parameters follow live values, such as azimuth computed from video. It is opt-in, and `SoundPlayer` stays the default.

## Changes

- **`phonotaxis/latest.py`: `LatestValue`.** A lock-free slot with a single writer. It holds `(seq, value, frame_id, t_capture_ns, t_write_ns)`, so a reader knows which video frame a value came from and how old it is.
- **`phonotaxis/soundengine.py`: `StreamingSoundPlayer`.** One persistent `sounddevice` output stream. In each audio block it:
  - mixes preloaded triggered sounds (`play()`/`trigger()`; `-1` stops);
  - renders a `SteeredSound` that follows a `LatestValue`, with per-block parameter ramps and phase continuity, and fades out when the value goes stale or steering is switched off;
  - logs the block, its estimated DAC time, the steering value's `frame_id` and age, the triggers, and any underflows.

  It has the same API as `SoundPlayer`, so existing paradigms work unchanged.
- **`PannedTone`:** an equal-power panned tone with `gain`, `azimuth` and `freq`.
- **`soundmodule.create_player()`** accepts `SOUND_BACKEND = 'stream'`, with the optional config keys `STREAM_DEVICE`, `STREAM_SAMPLERATE`, `STREAM_BLOCKSIZE` and `STREAM_LATENCY` (see `config_template.py`).
- **`devel/devel_latency_test.py`** works with the stream backend and prints the engine's `play()` → DAC estimate.
- **New `docs/sound_engine_guide.md`.**

## Measurements

Silent output on the development PC, not the rig. With an explicit latency (0.003 s, 128-sample blocks) on a `hw:` device, callback → DAC is 2.8 ms; with `latency='low'` it is 8–11 ms.

## Testing

- New `tests/test_soundengine.py`, using a fake stream, so no audio hardware is needed.
- Full suite: **231 passed**.

**Not yet measured on the rig's sound card.**

## Stack

Base: `main`. It is also merged into `video/2-main-chain`, which uses `LatestValue`. Merge this PR before that one, so its commit doesn't appear twice in the review.


🤖 Generated with [Claude Code](https://claude.com/claude-code)
