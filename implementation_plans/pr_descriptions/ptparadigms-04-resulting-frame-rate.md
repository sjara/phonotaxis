## Summary

- **`AravisVideoSource.fps` / `PySpinVideoSource.fps` now return `AcquisitionResultingFrameRate`**, the rate the camera delivers.
  - `requested_fps` returns the set `AcquisitionFrameRate`.
  - A warning names the limiting exposure time. For example: 209.9 fps requested, 49.6 delivered with a 20 ms exposure.
  - The paradigm's Camera FPS field now shows the delivered rate.
- **Aravis: chunk mode is configured before the stream is created.**
  - A USB3 stream's transfer size is fixed when the stream is created. A later change gave `SIZE_MISMATCH` buffers until the next open.
  - Chunk mode is now turned off explicitly when not requested. The camera keeps chunk mode across programs, and code that doesn't expect chunk data fails to decode every frame.
- **PySpin also turns chunk mode off** when not requested.

## Testing

All on the rig's Blackfly S:
- exposure 20 ms → 49.6 fps reported, with the warning;
- exposure 3 ms → 209.9 fps;
- six alternating chunks-on/off opens, each reading 20 of 20 frames. Before this change, the first chunks-off open after a chunks-on open read 0 of 20.

Pairs with phonotaxis `fix/measured-fps-gui-stalls`, which measures the delivered rate independently of the source.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
