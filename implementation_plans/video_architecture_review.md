# Video pipeline architecture: review and recommendations

**Goal:** real-time pose estimation (SLEAP) that triggers state-machine events and steers sounds
according to pose or kinematics, with latency as low as possible (eventually ~20 ms or less).

**Design priorities:** the system should be:
1. Efficient and fast
2. Easy to debug
3. Easy to extend (with new video-processing modules)

## What to keep from the current implementation (`video_multithreading`)

- `VideoSource`: an abstraction that separates camera backends from the rest of the code.
- Processing "strategies" written as plain, Qt-free callables (easy to test and reuse).
- Recording through an ffmpeg subprocess with GPU encoding.
- Dropping stale frames (`latest_only`), plus the benchmark tool and documentation.

## Issues

1. **Latency is underestimated.** Timestamps are taken after the frame is read, and the
   measurement stops at the display. Camera exposure and transfer, the state machine, and
   sound output are not included.
2. **Too many thread hops, ending in the GUI thread.** Each frame passes through several
   threads and buffers before reaching the state machine through the GUI event loop. Each hop
   adds wake-up time and GIL contention, and GUI repaints can delay events.
3. **One thread per module.** Stages that run strictly in sequence (pose → kinematics → event
   detection) gain no parallelism from separate threads and pay latency at each hop.
4. **No frame IDs and no defined result structure.** Results from different stages cannot be
   matched reliably to the same frame. Results are ad-hoc dictionary keys.
5. **Memory grows without limit.** Per-frame histories grow throughout the session.
6. **The recorder can silently drop frames** when encoding falls behind.
7. **No path for continuous control.** Steering sound by pose is a value that changes on every
   frame, not a discrete event, and it should not go through the state machine or the GUI.

## Recommended changes

- **Assign threads by timing requirement, not one per module.** One capture thread, one
  recording thread, and one real-time pipeline thread that runs an ordered list of stages
  synchronously on each frame. (This is how Bonsai itself behaves by default.)
- **Common frame packet.** Each frame carries an ID, a camera hardware timestamp, the image,
  and the results each stage adds. Per-stage timing is recorded automatically. Adding a module
  means writing one small stage.
- **Asynchronous workers only where measured to be needed,** e.g. if SLEAP is slower than the
  frame interval. The existing worker and bus code is reused there, and for fan-out at the
  edges (recorder, display, logging).
- **Two output paths that bypass the GUI thread:**
  discrete events go to the state machine, stamped with the frame's capture time;
  continuous control values go to a shared "latest value" that the sound engine reads on every
  audio block.
- **Run video in a separate process once SLEAP is added,** so inference does not compete with
  the GUI, state machine, and sound. Keeping the pipeline Qt-free makes this move easy.
- **Use the centroid tracker to crop around the animal for SLEAP** (top-down model) to speed up
  inference.
- **Debugging tools:** replay mode that runs the same pipeline on recorded video with
  identical results; a per-frame log of timings and outputs; frame IDs saved with the
  recorded video; and a hardware test (LED in view → sound output) to measure true
  end-to-end latency.

## Suggested order

1. Add hardware timestamps and frame IDs, and measure true end-to-end latency.
2. Refactor into a synchronous stage pipeline with timing, replay, and logging.
3. Add the event and continuous-control outputs that bypass the GUI.
4. Add SLEAP, measure it, then decide whether it needs an async worker or a separate process.
