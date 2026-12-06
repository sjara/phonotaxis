# Streaming Sound Engine

`phonotaxis/soundengine.py` provides `StreamingSoundPlayer`: **one persistent audio output
stream** that plays triggered sounds and a continuously **steered** sound (for example a tone
whose position follows the animal). It replaces opening a new stream (`SoundPlayer`) or a new
PCM device and thread (`AlsaPlayer`) for every sound, which adds setup time to every trigger.

## Using it

It has the same API as `SoundPlayer`, so a paradigm switches by changing one line, or by
setting `SOUND_BACKEND = 'stream'` in `config.py` and calling `soundmodule.create_player()`:

```python
from phonotaxis.soundengine import StreamingSoundPlayer

player = StreamingSoundPlayer(samplerate=192000, device='hw:D10s,0', blocksize=128, latency=0.003)
player.set_sound(1, sound)                 # Sound objects must use the stream's sample rate
player.connect_state_machine(state_machine)  # integerOutput -> play(): 1 plays, -1 stops all
...
player.close()
```

`play()` is thread-safe and never blocks: the sound starts at the next audio block. Several
sounds can play at once (they are mixed, then clipped to ±1).

## Steered sounds

The engine follows a `LatestValue` (`phonotaxis/latest.py`): a lock-free slot that one thread
writes and the audio callback reads on every block.

```python
from phonotaxis.latest import LatestValue
from phonotaxis.soundengine import StreamingSoundPlayer, PannedTone

steer = LatestValue()
player = StreamingSoundPlayer(samplerate=192000, steering=steer,
                              steered_sound=PannedTone(freq=4000, gain=0.3),
                              max_age_s=0.1)

# In video processing, once per frame:
steer.write({'azimuth': az, 'gain': 0.3}, frame_id=frame_id, t_capture_ns=t_capture_ns)

player.set_steering_enabled(False)   # e.g. from a state's output code; fades out
```

**Wiring in a paradigm:**
- A `ControlMapper` in the main chain (or a task's `TaskOutput.control` with
  `video_thread.add_task(task, control_output=player.steering)`) writes the steering value.
- The state machine switches the steered sound on and off with integer output codes:

```python
from phonotaxis.detectors import ControlMapper

video_thread.add_module(ControlMapper('azimuth', 'target_bearing', in_range=(-3.1416, 3.1416),
                                      out_range=(-1, 1), output=player.steering))
player.connect_state_machine(controller.state_machine, steering_on=100, steering_off=101)
sm.add_state(name='steer', ..., integerOut=100)      # steered sound fades in
```

The `integerOutput` connection is direct. With `SessionController(threaded=True)` it runs on
the control thread and never waits for the GUI.

On every block the callback ramps the parameters linearly from the previous block's values to
the newest ones, so changes do not click, and the tone's phase stays continuous.

- **No value yet, or a value older than `max_age_s`** (video stalled): the steered sound fades out
  over `ramp_blocks` blocks. It fades back in when fresh values return.
- **`set_steering_enabled(False/True)`**: same fade.
- **`PannedTone`** parameters:
  - `gain`: 0–1.
  - `azimuth`: −1 is left, 0 is centre, +1 is right. Panning is equal-power.
  - `freq`: Hz.

  Missing keys keep the constructor's defaults.
- **New steered sounds** subclass `SteeredSound`:
  - `prepare` allocates the buffers;
  - `to_params` turns a published value into a vector whose index 0 is the gain;
  - `render` adds one block into `out`, ramping from `p0` to `p1`.

## Measuring latency

Every block appends one row to a bounded log (`player.get_log()`, a NumPy structured array).
Each row holds:
- the block number;
- the callback time and the estimated DAC time of the block (`dac_ns`), from PortAudio's
  `outputBufferDacTime`;
- the `frame_id`, sequence number and age of the steering value used;
- the sounds started in the block and when they were requested;
- an underflow flag.

- `trigger_to_dac_ms(log)` gives the latency from `play()` to the DAC time of the block where
  each sound started.
- `player.append_to_file(h5file)` saves the log as `/soundLog` (pass the player in the
  `SaveData` containers).
- `capture_to_dac_ms(log)` gives the latency from the capture of the steering value's frame to
  the DAC, for every block. Joined with the video frame log on `frame_id`, it shows exactly
  which frame drove which audio.
- `player.underflow_count` counts audio underruns. They should stay 0. If they appear when SLEAP
  or other heavy processing runs, that is a measured reason to move that work to a separate
  process.

These are the engine's own estimates. Confirm them once with an oscilloscope:
`devel/devel_latency_test.py` with `SOUND_BACKEND = 'stream'` prints the engine estimate next
to each trigger.

### Measured so far (development PC, 48 kHz, silent output, 2 s per setting)

| Device | Block | `latency` | Callback → DAC (median / max) | Underflows |
|---|---|---|---|---|
| PipeWire (default device) | 64–256 | `'low'` | 14–22 ms | 0 |
| Onboard card, `hw:2,0` | 64 / 128 / 256 | `'low'` | 8.5 / 11.6 / 10.5 ms | 0 |
| Onboard card, `hw:2,0` | 64 | 0.002 s | 2.6 / 3.6 ms | 0 |
| Onboard card, `hw:2,0` | 128 | 0.003 s | 2.8 / 3.0 ms | 0 |
| Onboard card, `hw:2,0` | 256 | 0.006 s | 5.0 / 5.6 ms | 0 |

What these show:
- **Use a `hw:` device, not the default device.** The default goes through PipeWire, which
  adds buffering.
- **Set `latency` explicitly.** PortAudio's `'low'` still buffers about 8–11 ms, and with
  small blocks it calls the callback in bursts.
- **Still to do:** measure on the rig's own card (`hw:D10s,0`, 192/384 kHz) under load.

## Rules for the callback

The callback runs on the audio driver's thread and must finish well within one block (0.67 ms
for 128 samples at 192 kHz). It only slices, multiplies and adds NumPy arrays, mostly into
preallocated buffers. It never prints, takes a lock, or allocates large arrays. Keep it that
way when adding steered sounds.
