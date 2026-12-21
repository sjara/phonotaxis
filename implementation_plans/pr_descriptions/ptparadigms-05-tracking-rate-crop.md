## Summary

- **Tracking FPS** parameter (Camera params, default 60):
  - Tracking, kinematics, `LocomotionTask`, the display and the full-image video run on every k-th camera frame, where k = round(camera fps / tracking fps).
  - On the rig's 209.9 fps camera, 60 gives k = 3 (70 fps); 50 would give k = 4 (52.5 fps).
  - Changes apply live. The message bar shows the rate in use, also when the camera rate changes.
- **Crop video:**
  - A second recorder writes every camera frame, 480×480 (**Crop video size** parameter), centred on the tracked centroid of that frame.
  - It writes to `<name>_crop.mp4`, with its own `.frames.csv` sidecar (crop box and the frame its centroid came from).
- **Full-image video:** only the tracked frames (`EveryNth(k)`), at the tracking rate. Its frames are the same as the tracked frames in the HDF5 frame log.

`LocomotionTask` needs no change: points grow and shrink per second of capture time, and the thresholds are in px/s and rad/s.

**Note:** the kinematics smoothing window is in tracked frames. At k = 3 the default of 10 frames spans 143 ms instead of 48 ms.

## Testing

Run on the rig camera (headless):

| Video | Size | Frames | Rate |
|---|---|---|---|
| Crop | 480×480 | 1674, no gaps | 209.9 fps |
| Full image | 1440×1080 | every 3rd frame | 70.0 fps |

- Every crop frame had a centroid.
- No GUI stalls after Start.

Needs phonotaxis `video/tracking-rate`.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
