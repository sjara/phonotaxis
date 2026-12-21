# To do items for phonotaxis project

* fix comment on"ARDUINO_INPUTS_INVERSE" in phonotaxis/config.py
* fix sources.py videosource so it correctly says "file not found" when given an invalid path (file does not exist)
    * also ahve it be able to take paths with ~/ or tell you that it cannot use them
* add the the computer mouse is an option in the documentation for module 1 in ./examples/pipeline/README.md
* check why the resultbus size is hardcoded to 2 in videomodule.py
* double check if dropped frames are handled automatically when the ffmpeg encoder can't keep up, or if we need to have phonotaxis do something specific if/when that happens

### EX1
* figure out why it is skipping frames on the aravis camera (226 fps, skips 6 frames over about a minute)
* figure out why it is failing to use hardware timestamps
## Verify and close the video-pipeline branches

All of these branches are already merged into `develop` (each is an ancestor of it), so there
is nothing left to merge: verifying `develop` verifies them all. Sign each branch off with the
checks below, then delete it locally with `git branch -d <name>` (it refuses if the branch is
not merged) and, for those on GitHub, with `git push origin --delete <name>`.

Automated part (about 30 s; includes `tests/test_examples.py`, which runs all ten examples
headless on the simulated camera):

```bash
cd ~/src/phonotaxis
QT_QPA_PLATFORM=offscreen pytest tests/        # or: uv run --with pytest --with pytest-qt pytest tests/
```

Checks by hand run from `~/src/phonotaxis/examples`. `config.py` defaults to `aravis:0`, so pass
`--source` explicitly for the simulated camera.

| Branch | Tests | By hand (no rig) | On the rig |
|---|---|---|---|
| `camera_control` | `test_videothread.py` | none | `python ex01_capture_timestamps.py --source aravis:0 --fps 210`: the camera opens; reported and measured fps both about 210 |
| `video/recorder-sessions` | `test_recordworker.py` | `python ex09_recording.py --source synthetic --duration 5`: both videos and their `.frames.csv` written, no gaps | same with `--source aravis:0 --fps 210`: uses `h264_nvenc` |
| `video/1-frame-timing` | `test_timing.py` | `ex01` with `--source synthetic` (CAMERA; t_capture SD much smaller than arrival SD), `--source synthetic-host` (HOST), `--source synthetic --drop-every 50` (camera drops counted) | `python ../devel/devel_timestamp_quality.py --source aravis:0`: all frames CAMERA, no drops |
| `audio/streaming-engine` | `test_soundengine.py` | `python ex08_sound_steering.py --source mouse --sound null` | `python ex08_sound_steering.py --source aravis:0`: the tone pans with the animal. Last time on the rig the streaming player failed on `SOUND_DEVICE=15` ("Invalid number of channels") and fell back to `SoundPlayer`: fix or confirm here |
| `video/2-main-chain` | `test_pipeline.py` | `python ex02_main_chain_module.py --source synthetic`: `+` until budget warnings, then skipped frames. `python ex10_replay.py`: two replays identical | (optional) `python ../devel/benchmark_videothread.py`: main-chain timing at 210 fps |
| `video/3-observation-task` | `test_observation_task.py` | `ex03_kinematics.py --offline`, `ex06_task_logic.py --offline`; live `ex04_zone_events.py --source synthetic`, `ex05_threshold_detector.py --source synthetic`, `ex06_task_logic.py --source mouse` | a ptparadigms paradigm (locomotion) runs and saves `/videoTracking` |
| `video/4-outputs` | `test_outputs.py`, `test_controller.py` | `python ex07_events_to_state_machine.py --source synthetic --threaded`: `b` blocks the GUI; latency should not grow (it should without `--threaded`) | (optional) `python ../devel/devel_e2e_latency.py`: LED → camera → event latency |
| `examples/pipeline-modules` | `test_examples.py`, `test_simsources.py` | open each example once with `--source mouse`: window, keys, status panel | none |
| `fix/measured-fps-gui-stalls` | `test_rate_and_stalls.py`, `test_recordworker.py` | `python ex01_capture_timestamps.py --source synthetic --fps 50 --report-fps 210`: a warning, fps in use becomes 50 | camera at 20 ms exposure: warning, pipeline uses about 50 fps. Locomotion paradigm: video stays smooth after Start |
| `video/tracking-rate` | `test_tracking_rate.py` | `python ex09_recording.py --source synthetic --fps 200 --track-fps 50 --every 4 --crop 480 --duration 5`: crop video has every frame; tracking about 50 fps | ptparadigms `loco/tracking-rate-crop`, Tracking FPS 60: `<name>_crop.mp4` at 209.9 fps with no gaps, full video at 70 fps |
| `arduino/digital_inputs` | **none** | `python old_example_arduino_analog_inputs.py` with `HARDWARE_INTERFACE = 'emulator'` | with the Arduino and `INPUT_PINS`, `INPUT_PIN_TYPE = 'digital'` in `config.py`: each input follows its pin; `ArduinoControlWidget` labels pins correctly (e.g. `D53`) |

Not covered by automated tests: `arduino/digital_inputs` (no tests at all), and the streaming
sound player on the rig's sound card.

## Module documentation pages

Continue adding a page in `docs/modules/` for each module as we go through and close the
branches above, using `docs/modules/capture.md` as the template (Where it sits, Inputs, What it
does, Outputs, Parameters, Usage, Limits and pitfalls, See also). Define variables in
`docs/data_reference.md`, not on the module pages. For each new page:
* move the matching per-module content out of `docs/video_pipeline_guide.md` instead of
  copying it;
* cut the matching section of "What each module does" in `examples/README.md` down to a link;
* replace "(to write)" in the module table of `docs/README.md` with the link.

Pages still to write, with the branch where the module was introduced:
* main chain and modules, including the frame log (`video/2-main-chain`)
* kinematics; detectors (zones, thresholds, control mapper); task logic
  (`video/3-observation-task`)
* events to the state machine; state machine and control thread (`video/4-outputs`)
* recording, including tracking rate and crop (`video/recorder-sessions`, `video/tracking-rate`)
* replay (`video/2-main-chain`)
* `VideoThread`, the coordinator (`fix/measured-fps-gui-stalls`, `video/tracking-rate`)
* sound: `SoundPlayer` and the streaming engine (`audio/streaming-engine`)
* Arduino inputs and outputs (`arduino/digital_inputs`)
* state matrix; session controller and saving; emulator; GUI parameters; widgets
* also: say on the capture page and in ex01's docstring that the statistics come from the frame
  log
