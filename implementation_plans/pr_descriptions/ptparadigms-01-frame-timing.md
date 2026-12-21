## Summary

The FLIR camera sources now report the camera's hardware timestamp and frame ID with every frame, so phonotaxis can use the camera's own clock instead of host arrival times. This is the companion of phonotaxis `video/1-frame-timing`, which it needs.

## Changes

- **`custom_videosources.py`:** `read_frame()` returns a phonotaxis `FrameInfo` with the camera timestamp (in ns) and frame ID.
  - Aravis: `buffer.get_timestamp()` / `get_frame_id()`.
  - PySpin: `GetTimeStamp()` / `GetFrameID()`.
  - For USB3 Vision these come from the image leader and need no camera configuration.
- **Optional `enable_chunks=True`** turns on Timestamp/FrameID chunk data, used when the leader values read 0.
- **Aravis buffer handling:**
  - a buffer is pushed back only after its image and metadata have been read;
  - images are copied;
  - only `width*height` bytes are decoded (the payload can carry chunk data after the image).

## Testing

Checked on the rig's FLIR Blackfly S via Aravis at 210 fps (`devel/devel_timestamp_quality.py --source aravis:0`):
- every frame gets a `CAMERA` timestamp;
- frame interval 4.765 ms, SD < 0.001 ms (host arrival times: SD 0.063 ms).

**The PySpin path is not tested:** libSpinnaker is not installed on the development PC.

## Stack

Base: `rza_ptparadigms`. That branch is 5 commits ahead of `main` and not yet merged; merge it first, or retarget this PR to `main` and review those commits here. Next in the stack: `video/3-observation-task`.


🤖 Generated with [Claude Code](https://claude.com/claude-code)
