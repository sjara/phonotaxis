# Capture and video sources

Reads frames from a camera, a video file or a simulated camera, and gives each frame a
number and a capture time. Every other part of the video pipeline starts from its output.

**Source files:**
- `phonotaxis/videoworkers.py`: `CaptureWorker`, `FileCaptureWorker`, `FrameRateMeter`.
- `phonotaxis/videosource.py`: `VideoSource`, `FrameInfo`, `CV2VideoSource`, `ReplaySource`.
- `phonotaxis/sources.py`: `open_source()`, which opens a source from a name such as `aravis:0`.
- `phonotaxis/simsources.py`: `SimulatedCamera`.
- `phonotaxis/timing.py`: `CaptureClock`, `CaptureTimer`, `ClockMapper`.
- The rig's FLIR backends, `AravisVideoSource` and `PySpinVideoSource`, are in
  `ptparadigms/custom_videosources.py`.

## Where it sits

```
camera / file / simulated camera
   └─ VideoSource.read_frame()        image + hardware timestamp + camera frame counter
        └─ CaptureWorker              (own thread) frame_id, t_capture_ns, grayscale
             ├─► main chain           buffer of 2, newest frame only (tracking, kinematics, ...)
             └─► each recorder        queue of 420 frames (2 s at 210 fps)
```

- It runs on its own thread, started by `VideoThread`. It reads as fast as the source
  delivers frames.
- It publishes each frame to every subscriber without waiting for any of them. A slow
  consumer loses frames from its own buffer (counted), but can't slow capture down or
  delay the other consumers.
- You normally don't create it yourself: `VideoThread` creates it from the source you give.

## Inputs

- A `VideoSource`. Give `VideoThread` one of:
  - a source object, e.g. `open_source('aravis:0')` or `SimulatedCamera(fps=210)`;
  - a camera index (`0`), which opens an OpenCV camera;
  - a file path, which plays a video file.
- For each frame the source returns a `FrameInfo`:
  - `image`;
  - `t_arrival_ns`: when the read returned;
  - `hw_timestamp_ns`: the camera's timestamp, if it has one;
  - `camera_frame_id`: the camera's frame counter, if it has one.

## What it does

For each frame read:
1. **Numbers it:** `frame_id` = 0, 1, 2, … in order of arrival.
2. **Gives it a capture time**, `t_capture_ns`, on the `perf_counter_ns()` clock
   (`CaptureTimer`):
   - **With a hardware timestamp (CAMERA):** the camera's timestamp, mapped to the host clock.
     `ClockMapper` estimates the offset between the two clocks as the minimum of
     `arrival − hw` over the last 2 s, which follows slow drift between them.
   - **Without one (HOST):** the arrival time minus `config.CAMERA_LATENCY_OFFSET_MS`.
   - **Video file (FILE):** start time + frame number ÷ file fps.
   - **Replay of a recording (SIDECAR):** the original capture time, from the sidecar.
3. **Checks the hardware timestamp on every frame.** A missing, zero or non-increasing
   value, or a jump of more than 1 s beyond the host interval, makes that frame HOST. The
   first time, it prints one warning, and every such frame is counted in
   `capture_worker.clock.invalid_hw_count`. This usually means the camera's timestamps or
   chunk data aren't enabled.
4. **Counts camera drops:** gaps in `camera_frame_id`.
5. **Measures the frame rate** from the capture times (`FrameRateMeter`, over windows of
   about 1 s). It counts by the camera's frame counter when there is one, so frames lost on
   the way don't lower the rate.
6. **Converts the image to grayscale** and publishes the frame.

**Video files** use `FileCaptureWorker` instead. It paces the frames at the file's frame
rate (or `fps_limit`) and can loop or pause. In replay (`VideoThread(replay=True)`) it
doesn't pace at all, and the main chain processes every frame.

## Outputs

See the [data reference](../data_reference.md) for the full definitions.

- **One [`Frame`](../data_reference.md#frame) per frame read:**
  - `frame_id`;
  - `image`;
  - `t_capture_ns`, `t_capture_source`;
  - `t_arrival_ns`;
  - `wall_time`;
  - `camera_frame_id`;
  - `hw_timestamp_ns`.
- **The camera drop count**, `drop_counts()['camera']`: frames the camera produced but never
  delivered. It is None if the camera has no frame counter. The other
  [drop counters](../data_reference.md#drop-counters) belong to later stages.
- **The measured frame rate**, `capture_worker.measured_fps` (0.0 during the first second).
  `VideoThread` uses it as follows:
  - `video_thread.fps` starts at the rate the source reports, and switches to the measured
    rate once it is known;
  - the main chain's time budget, the recording frame rate and `Kinematics` in `'nominal'`
    mode use `video_thread.fps`;
  - `video_thread.reported_fps` keeps what the source reported;
  - if the two differ by more than 3 %, a warning is printed and the signal
    `fps_measured(measured, reported)` is emitted.

## Parameters

| Where | Name | Effect |
|---|---|---|
| `config.py` | `VIDEO_SOURCE` | The default source for the examples and scripts that use `open_source()`, e.g. `'aravis:0'` on the rig. The template sets `'cv2:0'`, the system's default camera; `'mouse'` needs no camera at all. Without this setting, `'mouse'`. |
| `config.py` | `CAMERA_LATENCY_OFFSET_MS` | Subtracted from the arrival time of HOST frames (default 0). |
| `config.py` | `CAMERA_INDEX` | The camera the paradigms open. |
| `open_source(spec, fps=)` | `fps` | Sets a simulated camera's rate, or the rate requested from a real camera. |
| `VideoThread(...)` | `fps_limit`, `loop`, `start_paused` | Video files: playback rate limit, looping, start paused. |
| `VideoThread(...)` | `replay=True` | Process every frame of a file in order, as fast as possible. |

### Source names for `open_source()`

| Name | Source |
|---|---|
| `mouse` | Simulated camera: a dark blob follows the mouse pointer over the video widget. Hardware timestamps and frame counter, like the FLIR camera. |
| `synthetic`, `synthetic:circle`, `synthetic:still` | Simulated camera: the blob moves by itself on a figure eight, a circle, or stays still. |
| `synthetic-host` | Simulated webcam: no hardware timestamps, no frame counter, more arrival jitter. |
| `cv2:N` (or `N`) | OpenCV camera number N (webcams). HOST clock. |
| `file:PATH` (or `PATH`) | A video file, played at its frame rate. FILE clock. |
| `replay:PATH` | A recording plus its sidecar: original frame IDs and capture times. SIDECAR clock. |
| `aravis:N`, `pyspin:N` | The rig's FLIR camera, through Aravis or Spinnaker. Needs `ptparadigms` (found at `$PTPARADIGMS_PATH`, `config.PTPARADIGMS_PATH`, or next to this repository). |

`SimulatedCamera` also takes `drop_every=N`, which skips one frame in N to exercise the drop
counters, and `reported_fps=`, which reports a rate other than the one it delivers, to
reproduce a camera limited by its exposure time.

## Usage

```python
from phonotaxis.sources import open_source
from phonotaxis.videomodule import VideoThread

source = open_source('aravis:0', fps=210)        # or 'mouse' with no rig
video_thread = VideoThread(source, tracking=True)
video_thread.fps_measured.connect(lambda measured, reported:
    print(f'camera delivers {measured:.1f} fps, not {reported:.1f}'))
video_thread.start()
...
print(video_thread.fps, video_thread.drop_counts()['camera'])
video_thread.stop()
```

To add a camera backend, subclass `VideoSource`:
- implement `open`, `read`, `release`, and the `fps`, `frame_width` and `frame_height`
  properties;
- to provide metadata, override `read_frame()` to return a `FrameInfo` with
  `hw_timestamp_ns` (ns, on the camera's clock) and `camera_frame_id`;
- set `provides_hw_timestamps = True` and `provides_frame_ids = True`.

The rest of the pipeline needs no changes. The timestamps are checked at run time, so a
camera that reports zeros falls back to host time instead of failing.

## Limits and pitfalls

- **A camera can deliver less than it was asked for.** A FLIR camera set to 210 fps
  delivers at most about 1 / exposure time, e.g. 50 fps with a 20 ms exposure, and its
  requested rate still reads 210. Trust `video_thread.fps`, or the `fps_measured` warning,
  not the requested rate.
- **`t_capture_ns` values only mean something as differences.** The perf_counter clock
  starts at an arbitrary point.
- **HOST frames are less precise.** A capture time from arrival includes transfer jitter
  (on the rig, SD 0.063 ms against 0.004 ms from hardware timestamps) and an unknown fixed
  delay. Calibrate that delay per rig with `devel/devel_e2e_latency.py` and set it as
  `CAMERA_LATENCY_OFFSET_MS`.
- **Images are converted to grayscale** before anything else sees them, including the
  recorders.
- **`frame_id` has no gaps from camera drops**, because the camera never delivered those
  frames. Use `camera_frame_id` or `drop_counts()['camera']` to see them.

## See also

- Example: `examples/ex01_capture_timestamps.py` shows frame IDs, capture times, clock
  sources, drops and the measured frame rate. Try `--source synthetic --fps 50
  --report-fps 210` to reproduce a camera that delivers less than it reports.
- Tests:
  - `tests/test_timing.py`: clocks and hardware-timestamp checks;
  - `tests/test_simsources.py`: the simulated camera;
  - `tests/test_rate_and_stalls.py`: the measured frame rate.
- Checking a camera: `devel/devel_timestamp_quality.py --source aravis:0` measures its
  timestamp quality.
- [Video pipeline guide](../video_pipeline_guide.md): how capture fits with the rest of the
  pipeline.
