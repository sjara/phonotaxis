# Data reference

What every variable passed between modules, or saved to disk, means. Module pages list
which of these they take and produce, and link here for the definitions.

- [Clocks and units](#clocks-and-units)
- [Frame](#frame): one captured frame
- [Observation](#observation): the animal on one frame
- [Event](#event): a discrete event for the state machine
- [TaskOutput](#taskoutput): task logic's answer to one observation
- [Frame log](#frame-log): one row per processed frame
- [Recording sidecar](#recording-sidecar-framescsv): one row per frame written to video
- [Sound DAC log](#sound-dac-log): one row per audio block
- [Drop counters](#drop-counters)
- [HDF5 session file](#hdf5-session-file)

---

## Clocks and units

| Clock | Variables (suffix) | What it is |
|---|---|---|
| **perf_counter** | `*_ns`: `t_capture_ns`, `t_arrival_ns`, `t_onset_ns`, `t_emit_ns`, `dac_ns`, `source_timestamp`, … | `time.perf_counter_ns()` (`phonotaxis.timing.now_ns()`): monotonic, in nanoseconds. It starts at an arbitrary point (about when the computer booted), so a value means nothing on its own: use differences, or compare it with other values from the same run. Every timing in the pipeline uses it. |
| **wall clock** | `wall_time`, `timestamps` (in older files) | `time.time()`: seconds since 1970. Use it to match phonotaxis data with data recorded on other systems. It can jump (clock adjustments), so never use it for intervals. |
| **camera clock** | `hw_timestamp_ns` | The camera's own hardware timestamp, in ns since the camera's own start. It is converted to the perf_counter clock to give `t_capture_ns`. |

`/events` in the HDF5 file stores a clock pair (`clock_pair_time`, `clock_pair_perf_counter_ns`)
to convert between the two host clocks:
`time = clock_pair_time + (perf_ns − clock_pair_perf_counter_ns) / 1e9`.

Other units: positions in pixels (image coordinates: x to the right, y **down**), angles in
radians, velocities in px/s and rad/s. Missing values: -1 in integer fields, NaN in float
fields.

### `t_capture_source` codes (`phonotaxis.timing.CaptureClock`)

| Code | Name | `t_capture_ns` is |
|---|---|---|
| 0 | `CAMERA` | The camera's hardware timestamp, converted to the perf_counter clock. The most precise. |
| 1 | `HOST` | The time the frame reached the computer, minus `config.CAMERA_LATENCY_OFFSET_MS`. Used for cameras without hardware timestamps (webcams), or for a frame whose hardware timestamp was invalid. |
| 2 | `FILE` | Computed for a video file: start time + frame number ÷ file fps. |
| 3 | `SIDECAR` | Copied from a recording's sidecar during replay: the original capture time. |
| -1 | (unknown) | Not known, e.g. an Arduino event has no frame. |

---

## Frame

One captured frame, as it leaves the capture worker (`phonotaxis.pipeline.Frame`). Inside
the main chain it is `packet.frame`.

| Field | Type | Meaning |
|---|---|---|
| `frame_id` | int | The frame's number in this session: 0, 1, 2, … in the order frames reached phonotaxis. A frame the camera dropped never gets one, so `frame_id` has no gaps from camera drops. Every later stage uses it to refer to the frame. |
| `image` | uint8 array (height × width) | The pixels, converted to grayscale. |
| `t_capture_ns` | int, perf_counter ns | When the frame was captured; see `t_capture_source`. |
| `t_capture_source` | int | Where `t_capture_ns` came from (codes above). |
| `t_arrival_ns` | int, perf_counter ns | When the frame reached the computer. `t_arrival_ns − t_capture_ns` is the transfer delay. |
| `wall_time` | float, s | Wall-clock time (`time.time()`) at arrival. |
| `camera_frame_id` | int or None | The camera's own frame counter (None, or -1 when saved, if the camera has none). A step of more than 1 between frames means the camera dropped frames. |
| `hw_timestamp_ns` | int or None | The raw hardware timestamp on the camera clock (None if the camera has none). |

---

## Observation

What is known about the animal on one frame (`phonotaxis.pipeline.Observation`), produced by
`Kinematics`. It contains no task concepts. When nothing was tracked, `valid` is False, `x`
and `y` are -1 and the velocities are 0.

| Field | Type, unit | Meaning |
|---|---|---|
| `frame_id`, `t_capture_ns`, `t_capture_source` | | The frame it describes (see [Frame](#frame)). |
| `x`, `y` | float, px | Centroid of the tracked animal. |
| `orientation` | float, rad | Angle of the body axis, from the shape of the tracked blob. It is an axis: it does not say which end is the head. |
| `area` | float, px² | Area of the tracked blob. |
| `velocity` | float, px/s | Speed: distance between consecutive smoothed positions ÷ the time between their captures. |
| `heading` | float, rad | Direction of movement, `atan2(dy, dx)` in image coordinates. Unlike `orientation`, it comes from where the animal moved, not from its shape. |
| `angular_velocity` | float, rad/s | How fast `orientation` turns (absolute value: speed of turning, not direction). |
| `dt` | float, s | Time since the previous tracked frame: the time step of the velocities. NaN if there is none. |
| `valid` | bool | False when nothing was tracked on this frame. |
| `wall_time` | float, s | Wall-clock time of the frame, for matching with other systems. |

---

## Event

A discrete event for the state machine (`phonotaxis.pipeline.Event`), produced by detectors
and task logic.

| Field | Type | Meaning |
|---|---|---|
| `name` | str | `{input}in` when a condition starts, `{input}out` when it ends, e.g. `Portin`, `fastout`, `Goalin`. The state matrix refers to events by these names. |
| `frame_id`, `t_capture_ns` | int | The frame on which the event was emitted. With a minimum dwell time, that is the frame that completed the dwell, not the one where the condition started. |
| `t_onset_ns` | int or None, perf_counter ns | Capture time of the frame where the condition actually started. `t_capture_ns − t_onset_ns` is the dwell. |
| `source` | str | Name of the module or task that emitted it. |
| `t_capture_source` | int | Clock code of `t_capture_ns`. |

---

## TaskOutput

Task logic's answer to one observation (`phonotaxis.pipeline.TaskOutput`).

| Field | Type | Meaning |
|---|---|---|
| `frame_id`, `t_capture_ns` | int | The observation it answers. |
| `events` | list of [Event](#event) | The task's events on this observation, e.g. `Goalin`. |
| `control` | dict name → float | Continuous values for outputs such as sound, e.g. `{'azimuth': 0.3}`. |
| `vars` | dict name → value | The task's state, named by the paradigm (e.g. `points`, `distance`, `trial`). Saved, one row per observation. |

Commands sent to a task (`task.command('reset', ...)`) are recorded in its `command_log`, with
the `frame_id` of the first observation they applied to.

---

## Frame log

One row per frame processed by the main chain (`VideoThread.frame_log`, saved as
`/videoTracking/frameLog`). Each column is an array.

| Column | Meaning |
|---|---|
| `frame_id`, `camera_frame_id`, `t_capture_ns`, `t_capture_source`, `t_arrival_ns`, `wall_time` | The frame (see [Frame](#frame)). |
| `t_chain_start_ns`, `t_chain_end_ns` | When the main chain started and finished this frame (perf_counter ns). `t_chain_end_ns − t_capture_ns` is the processing latency. |
| `skipped_total` | Frames the main chain had skipped so far (running count). |
| `error`, `error_message` | Whether a module raised an exception on this frame, and its message (messages are in the `errors` table). |
| `params_changed` | True on frames where a parameter change was applied before processing. |
| `events` | Number of events emitted on this frame. |
| `dur_us.<module>` | How long each module's step took, in µs, e.g. `dur_us.contour_tracker`, `dur_us.kinematics`. |
| `contour_tracker.x`, `.y`, `.area`, `.orientation` | The tracker's output (x, y are -1 when nothing was tracked). |
| `kinematics.velocity`, `.heading`, `.angular_velocity`, `.valid` | From the [Observation](#observation). |
| `<module>.<field>` | Whatever each added module returns from `log_fields()`, e.g. `roi_brightness.mean`. |
| `merge.<name>.frame_id`, `merge.<name>.age_us` | For modules that read the newest output of an asynchronous worker: which frame that output came from, and how old it was. |

---

## Recording sidecar (`.frames.csv`)

Written by each recorder next to its video, `<video>.frames.csv`: one row per frame written,
in the order of the video's frames. Row *n* describes video frame *n*.

| Column | Meaning |
|---|---|
| `frame_id`, `camera_frame_id`, `t_capture_ns`, `t_capture_source`, `t_arrival_ns`, `hw_timestamp_ns`, `wall_time` | The frame (see [Frame](#frame)). `frame_id` ties each video frame to the frame log, Observations and events. |
| `crop_x`, `crop_y`, `crop_w`, `crop_h` | Cropped videos only: the crop box in the full image (px). |
| `crop_center_frame_id` | Cropped videos only: the tracked frame whose centroid placed the box (-1 before any tracking). |

Gaps in `frame_id`, beyond those expected from frame selection (e.g. every 7th frame), are
frames the recorder lost.

---

## Sound DAC log

One row per audio block of the streaming sound player (`StreamingSoundPlayer.log()`, saved as
`/soundLog`).

| Column | Meaning |
|---|---|
| `block` | Block number. |
| `t_callback_ns` | When the audio callback computed the block (perf_counter ns). |
| `dac_ns` | Estimated time the block's first sample reaches the sound card output. |
| `frame_id` | Frame of the steering value used in this block (-1 if none). |
| `value_seq` | Sequence number of that value (0 if none). |
| `value_age_ns` | How old the value was when the block was computed (-1 if none). |
| `steer_gain` | Gain of the steered sound at the end of the block (0 when faded out). |
| `n_started` | Number of triggered sounds started in this block. |
| `first_sound_id`, `first_request_ns` | The first sound started in this block, and when it was requested (`play()` call). |
| `underflow` | True if the sound card ran out of samples. |

`dac_ns − t_capture_ns` (of the frame used) is the latency from camera to sound.

---

## Drop counters

`VideoThread.drop_counts()`: frames lost or skipped at each point of the pipeline. In a
healthy live session everything is 0 except possibly `main_chain`.

| Key | Meaning |
|---|---|
| `camera` | Frames the camera produced but never delivered (gaps in `camera_frame_id`). None if the camera has no frame counter. |
| `main_chain` | Frames the main chain skipped because a newer one was waiting (it was still busy). |
| `bus` | Items overwritten in each frame subscription before being read, by publisher. |
| `skipped` | Inputs skipped by `latest_only` asynchronous workers. |
| `recorder`, `recorders` | Frames lost before being written to video (default and extra recorders). |
| `frame_log` | Rows lost because the frame-log writer fell behind. |
| `tasks` | Observations lost because a task's queue overflowed (an error). |

---

## HDF5 session file

| Path | Written by | Content |
|---|---|---|
| `/events` | `SessionController` | State-machine events: `timestamp`, `event`, `next_state`, `trial`, `source_timestamp` (perf_counter ns of the event's source, e.g. the frame's capture time; -1 unknown), `t_capture_source`. Attributes: the clock pair. |
| `/videoTracking/timestamps`, `centroid_x`, `centroid_y` | `VideoThread.append_to_file` | Wall time and centroid per processed frame (as in older files). |
| `/videoTracking/frame_id`, `t_capture_ns`, `t_capture_source` | | Frame identity and capture time, same rows. |
| `/videoTracking/frameLog/` | | The [frame log](#frame-log). |
| `/videoTracking/events/` | | Every pipeline [event](#event): `name`, `frame_id`, `t_capture_ns`, `t_onset_ns`, `source`, `t_emit_ns` (when it was emitted), `t_capture_source`. |
| `/videoTracking/tasks/<name>/` | | One row per observation: `frame_id`, `t_capture_ns` and the task's `vars`; `commands/` holds the command log. |
| `/videoTracking` attributes | | `kinematics_dt_mode`, `kinematics_smoothing_window`. |
| `/soundLog/` | `StreamingSoundPlayer.append_to_file` | The [DAC log](#sound-dac-log). Attributes `samplerate`, `blocksize`, `underflow_count`. |

Videos are separate files, each with its [sidecar](#recording-sidecar-framescsv).
