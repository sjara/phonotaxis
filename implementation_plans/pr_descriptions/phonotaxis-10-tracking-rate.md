## Summary

Live tracking doesn't need the camera's 210 fps. This PR lets the main chain run slower than the camera, while the recorders still get every frame.

- **`VideoThread.set_tracking_fps(fps)`** (or `VideoThread(..., tracking_fps=fps)`) runs the tracking at a lower rate.
  - **Grid:** `MainChain(process_every=k)` processes only frames with `frame_id % k == 0`, where k = round(camera fps / fps). The processed frames stay evenly spaced, and a replay keeps the same ones.
  - **Camera rate changes:** k follows the measured camera rate, with hysteresis so that 210/60 = 3.5 doesn't flip between 3 and 4.
  - **Reporting:** `tracking_fps` and `process_every` give what is in use.
  - **Counters:** frames left out on purpose are counted in `chain.decimated`, not `skipped`.
  - **Time budget:** it is now per processed frame.
- **The crop follows the centroid of the frame it crops.** `tracker_center` is now a `LatestHistory`: a `LatestValue` that also keeps recent values by frame. `CropTransform` crops each frame around the newest tracked frame at or before it.
  - Before, it used the newest centroid at write time. On the rig, a recorder running behind cropped frame N around the centroid of frame N+54, ahead of the animal.
- **Encoder test shared between threads:** a thread waits for a test already in progress instead of starting its own. `encoder_checked()` reports whether the answer is cached.
- **Example 9 `--track-fps`:** shows a 480×480 crop at the camera rate, with the full image on the tracking grid.

## Rig test

Locomotion paradigm on the Blackfly at 209.9 fps, Tracking FPS 60 → k = 3, 70 fps.

| Video | Size | Frames | Rate |
|---|---|---|---|
| Crop | 480×480 | 1674, no gaps | 209.9 fps |
| Full image | 1440×1080 | every 3rd frame | 70.0 fps |

- The crop's centroid is 0–4 frames old and never from a later frame.
- The GUI thread never stalls more than 26 ms after Start.

## Tests

- New `tests/test_tracking_rate.py` covers:
  - grid selection in replay and live, with separate counters;
  - the budget;
  - the step and its hysteresis;
  - `LatestHistory`;
  - a late recorder cropping around the centroid of its own frame;
  - end to end: tracking at 1/4 of the frames while the crop records every frame.
- New `test_examples` case for `--track-fps`.
- 349 tests pass.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
