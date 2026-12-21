## Summary

Events now go to the state machine straight from the pipeline thread that produced them, never through the GUI thread. Each event carries the capture time of its frame, so its latency is logged. Optionally, the state machine and its timers run on their own `ControlThread`, so a busy GUI can no longer delay or reorder them. Continuous control values (e.g. sound steering) flow from task logic to the audio callback. This is branch 4 of the connection-model plan, and the last in the stack. It also rewrites `docs/video_pipeline_guide.md` for the new architecture.

## Changes

- **`StateMachine`:**
  - `process_input` and the new `post_event` take `(event, source_time, source_clock, frame_id)`. The new `eventLogged` signal carries the source time and clock, including through `pause`/`resume`.
  - Calls from other threads are marshalled to the machine's own thread: blocking for control calls (`set_state_matrix`, `start`, `force_state`, ...), queued for events.
  - The thread check uses Python thread idents, not `QThread.currentThread()`.
  - Internal slots are real `pyqtSlot`s, so they follow `moveToThread`, and timers are children of the machine, so they move with it.
- **New `phonotaxis/controlthread.py`: `ControlThread`.**
  - `SessionController(threaded=False)` keeps today's behaviour by default.
  - Paradigms opt in with `config.THREADED_STATE_MACHINE` (default `False`).
  - Call `controller.close_control_thread()` on close.
- **Controller:** logs and saves `source_timestamp` and `t_capture_source` for each event in `/events`, plus a `time.time()`/`perf_counter` pair (as attributes) to convert between the clocks.
- **`EventRouter`** posts with `post_event`, using the frame's capture time and clock as the source. `via_gui=True` keeps the old Qt hop. Events carry `t_capture_source`.
- **`StreamingSoundPlayer`:**
  - `connect_state_machine(steering_on=, steering_off=)`: integer output codes that switch steering on and off.
  - `append_to_file` saves the per-block DAC log in `/soundLog`.
  - `VideoThread.add_task(control_output=...)` writes `TaskOutput.control` to a `LatestValue`, e.g. `player.steering`.
- **New `phonotaxis/gcguard.py`.** Python's cyclic garbage collector runs on a GUI-thread timer. `create_app` installs it unless `config.GC_IN_GUI_THREAD = False`. This was found through a segfault: a collection triggered in a worker thread destroyed GUI QObjects off their thread.
- **Smaller changes:**
  - `soundmodule.create_player(backend=...)`;
  - `devel_e2e_latency.py --threaded`;
  - `config_template.py` gains `THREADED_STATE_MACHINE` and `GC_IN_GUI_THREAD`.
- **Docs:**
  - `docs/video_pipeline_guide.md` is rewritten around the three layers, the thread map and the event path. The `ResultBus`/`ProcessWorker` API moves to a "custom asynchronous workers" section, and the pre-chain benchmark numbers are labelled as such.
  - `docs/paradigm_guide.md` gains a "Task Logic" section.
  - `docs/sound_engine_guide.md` covers steering and the DAC log.

## Behaviour changes

- `/events` gains two columns, `source_timestamp` and `t_capture_source`. `tests/test_controller.py` is updated for them.
- Garbage collection moves to the GUI thread by default.
- **Known and pre-existing:** an event that arrives while the state machine is paused (between trials) is logged twice, on arrival and again on `resume()`. This is the same as on `main`; the PR only documents it.

## Testing

- New `tests/test_outputs.py`:
  - `post_event` from 8 threads with running timers;
  - a threaded session;
  - source times saved;
  - end to end: zone detector → state machine → sound trigger, and steering → audio callback;
  - control-thread release safety;
  - the GC guard.
- Full suite: **310 passed**.
- Both ptparadigms paradigms ran end to end offscreen with `THREADED_STATE_MACHINE = True` and the streaming player. Events went through the control thread, `/soundLog` was saved, and no frames were dropped.

**Not yet done on hardware:**
- the LED → sound latency test (`devel_e2e_latency.py --path chain --threaded`);
- `StreamingSoundPlayer` on the rig's sound card;
- re-running the benchmarks on an idle rig PC.

## Stack

Base: `video/3-observation-task`. Companion PR: ptparadigms `video/4-outputs`.


🤖 Generated with [Claude Code](https://claude.com/claude-code)
