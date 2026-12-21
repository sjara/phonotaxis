# Video pipeline architecture: review and recommendations

**Goal:** real-time pose estimation (SLEAP) that triggers state-machine events and steers sounds
according to pose or kinematics, with latency as low as possible (eventually ~20 ms or less).

**Design priorities:** the system should be
1. **efficient and fast,**
2. **easy to debug,** and
3. **easy to extend with new video-processing modules.**

*Last updated: 2026-12-04. Revised after reading Ramzy's design documents (plans, benchmarks, and design history).*

## Overall assessment

The worker/bus framework (`video_multithreading`, merged to `main`) is a sound base and should be
kept. Its decisions were driven by measurement: a benchmark of the real code path, mask caching,
preallocated ring buffers, an event-driven coordinator, Numba (GIL-free) kinematics, and
dropping Cython when it showed no gain. Measured overhead between workers is small (~2–3 ms mean
at ~209 fps). What is missing is mainly at the **edges**: how frames are identified and timed,
and how results leave the pipeline.

## What to keep

- `VideoSource` (camera abstraction), `ResultBus` (fan-out), the generic `ProcessWorker` with
  injected Qt-free strategies, `latest_only` for slow stages, the ffmpeg `RecordWorker`, and the
  benchmark tool.

## Remaining issues

1. **No clean output path (most important).** Results reach the GUI thread, which polls
   strategy state inside the display slot. Goal detection and tone generation run in the GUI
   thread. The full-frame display signal fires at camera rate with no dropping, so the Qt queue
   can grow. This is the path that closed-loop sound feedback depends on.
2. **No frame IDs or camera timestamps.** Timestamps are host time taken after `read()`. This
   prevents matching results from different stages or processes to the same frame. It also
   makes aligning video with data error-prone, and the latency numbers leave out camera
   latency.
3. **Hard to trace errors to frames.** There is no per-frame log of stage timings and
   outputs. (Example: a `dt` bug that made speeds read ~7× too low went unnoticed for months.)
4. **Silent drops.** Drops are silent everywhere, including the recorder.
5. **Unbounded growth.** Per-worker histories grow throughout the session.
6. **The coordinator drains every worker's output buffer,** which races with other readers and
   emits any result that happens to contain a frame.
7. **True end-to-end latency is unmeasured.** The benchmark is headless and stops at the GUI
   slot.

## Recommended changes

- **Output paths that bypass the GUI thread:** discrete events go to the state machine,
  stamped with the frame's capture time; continuous control values (for sound steering) go to
  a shared "latest value" that the sound engine reads on every audio block. The GUI display
  becomes a throttled, droppable preview.
- **Frame IDs and camera hardware timestamps** in every message, saved with the video.
- **Allow a worker to run a chain of strategies** (e.g. tracker → kinematics → detectors),
  with automatic per-stage timing. Cheap stages then run in sync on every frame, deterministically,
  without having to handle skipped frames. Separate `latest_only` workers remain for slow stages.
- **SLEAP in a separate process** (as Ramzy's analysis also concluded), fed frames through
  shared memory, returning frame-tagged poses with latest-frame semantics. For steering, the
  key metric is how old the most recent pose is, not how often poses arrive.
  Use the centroid tracker to crop around the animal for faster inference.
- **Debugging tools:** a bounded per-frame log (IDs, timings, outputs); counted and logged
  drops; deterministic replay of recorded video; and a hardware test (LED in view → sound
  output) for true end-to-end latency.

## Suggested order

1. Add frame IDs and camera timestamps; measure true end-to-end latency.
2. Build the event and continuous-control outputs that bypass the GUI; throttle the display.
3. Add chained strategies with per-stage timing, the per-frame log, and drop counting.
4. Add SLEAP in its own process, measure it, then tune.
