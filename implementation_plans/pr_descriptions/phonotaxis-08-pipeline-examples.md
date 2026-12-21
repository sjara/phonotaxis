## Summary

One runnable example for each module of the new video pipeline, and an emulation mode, so the whole pipeline can be developed and checked without a rig. Each example states what goes in, what comes out, and what to look for. When something fails, the example points to the module responsible.

## Examples (`examples/pipeline/`)

| # | Module | Input → output |
|---|---|---|
| 1 | capture + `VideoSource` | camera → `frame_id`, `t_capture_ns`, clock source, drop counters |
| 2 | `MainChain`, writing a `Module` | `FramePacket` → output, logged and timed; time budget |
| 3 | `Kinematics` | centroid + capture time → `Observation` (`--offline`: no video) |
| 4 | `ZoneDetector` | `Observation` → zone events, dwell |
| 5 | `ThresholdDetector` | `Observation` → level + events, hysteresis |
| 6 | `TaskLogic` | every `Observation` → `TaskOutput`; commands (`--offline`: no video) |
| 7 | `EventRouter`/`VideoInterface` + `StateMachine` (+ `ControlThread`) | events → transitions, with latency from capture |
| 8 | `ControlMapper` + `StreamingSoundPlayer` | `Observation` → sound parameter per audio block |
| 9 | `RecordWorker`, `EveryNth`, `CropTransform` | raw frames → videos + sidecars |
| 10 | `ReplaySource` | recording → the same outputs, deterministic |

Every example takes `--source`, so the same script runs on any of these sources: the mouse-driven simulated camera (the default), a self-moving simulated camera, a webcam, a file, a replay, or the FLIR camera (`aravis:0`).

## Emulation

- **`phonotaxis/simsources.py`: `SimulatedCamera`.** A camera emulator that runs in real time. It reports hardware timestamps on its own clock and a frame counter, adds transfer jitter, and drops frames when the reader falls behind; drops can also be forced. `clock='host'` emulates a webcam.
- **`phonotaxis/sources.py`: `open_source(spec)`.** Shared by the examples and the devel scripts. The default comes from `config.VIDEO_SOURCE` (`'mouse'` in `config_template.py`).
- **Sound:** `soundengine.NullOutputStream` / `create_player(backend='null')` run the streaming engine without a sound card, with the same timing and DAC log.
- **`VideoWidget`:** mouse position in image coordinates (`connect_mouse_source`) and drawing overlays.

## Fix

`VideoThread(replay=True)` was paced at the file's frame rate instead of running as fast as possible: it passed `fps_limit=None`, which `FileCaptureWorker` treats as "use the file fps". Replays are now about 8× faster, with identical results.

## Testing

- New `tests/test_examples.py` runs all examples headless, in parallel, on the simulated camera, and checks the numbers each one reports (about 6 s).
- New `tests/test_simsources.py` covers the simulated camera, the source specs, the null stream and the widget.
- Full suite: **334 passed**.
- Screenshots of the example windows were checked offscreen.

**Not yet tried with the FLIR camera** (`--source aravis:0`) or the rig sound card.

## Stack

Base: `video/4-outputs`.


🤖 Generated with [Claude Code](https://claude.com/claude-code)
