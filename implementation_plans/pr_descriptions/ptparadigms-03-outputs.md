## Summary

The locomotion paradigm now uses the streaming sound engine and can run its state machine on a control thread. This is the companion of phonotaxis `video/4-outputs`, which it needs.

## Changes

- **Streaming sound.** `soundmodule.create_player(backend='stream')` gives a `StreamingSoundPlayer`, with a preloaded bank of tick sounds (`SOUND_ID_TICK + p`). If the stream can't be opened, it falls back to `SoundPlayer` and shows a message.
- **Optional control thread.** `SessionController(threaded=getattr(config, 'THREADED_STATE_MACHINE', False))`: the state machine runs on a `ControlThread` only when the rig config opts in.
- **Saved data.** The per-block DAC log is saved with the session in `/soundLog`.
- **Clean shutdown.** `closeEvent` releases the control thread and closes the player.

## Testing

- Ran end to end offscreen on a synthetic video with the emulator, with `THREADED_STATE_MACHINE = True`:
  - the state machine ran on the `ControlThread`;
  - the streaming player was active (about 4,500 audio blocks logged);
  - `Goalin` was logged with its source capture time;
  - `/soundLog` was saved;
  - no frames were dropped.
- In one run, the stream couldn't open the PulseAudio device (most likely still held by the previous process). The fallback to `SoundPlayer` worked, and the next run opened the stream normally.

**Not yet tested on the rig's sound card.**

## Stack

Base: `video/3-observation-task`. Merge together with phonotaxis `video/4-outputs`.


🤖 Generated with [Claude Code](https://claude.com/claude-code)
