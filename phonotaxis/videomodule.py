"""
Record video and trigger events from video.
"""

import sys
import os
import time
import cv2
import numpy as np
from typing import Dict, List, Optional, Tuple
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtCore import QThread, pyqtSignal, Qt, QObject
import threading
from .videoworkers import CaptureWorker, ProcessWorker, RecordWorker, ContourTracker, FileCaptureWorker
from .pipeline import AsyncLossless, EventSink, FrameLog, MainChain, Observation, Topic
from .modules import Tracker
from .kinematics import Kinematics
from .detectors import ZoneDetector, check_zone, point_in_zone
from .task import TaskLogic, _TaskModule
from .latest import LatestHistory, LatestValue
from .resultbus import ResultBus, WorkerResult, SharedBuffer
from .videosource import VideoSource, CV2VideoSource
from .timing import probes

# --- Configuration ---
#FOURCC_CODEC = cv2.VideoWriter_fourcc(*'XVID')  # Codec for AVI files. 'MP4V' for .mp4
FOURCC_CODEC = cv2.VideoWriter_fourcc(*'MP4V')  # Codec for AVI files. 'MP4V' for .mp4
RECORDING_FPS = 60  # Desired FPS for the output video. Can be adjusted or derived from camera.
DEFAULT_BLACK_THRESHOLD = 128  # Trigger sound when average pixel intensity is less than this
DEFAULT_MINIMUM_AREA = 4000  # Minimum area of the largest contour to consider it significant

class _DisplayAck(QObject):
    """Lives in the GUI thread; records that a display signal was delivered.

    ``VideoThread`` emits the next ``frame_processed`` / ``task_updated`` only
    after the previous one has reached the GUI thread (or after
    ``timeout_s``, in case no event loop runs), so a busy GUI thread never
    finds a queue of stale frames when it comes back.
    """
    def __init__(self, timeout_s=1.0):
        super().__init__()
        self.timeout_s = timeout_s
        self._sent = {}         # kind -> perf_counter of its pending signal

    def ready(self, kind):
        """True if a ``kind`` signal ('frame', or a task name) may be emitted now."""
        t = self._sent.get(kind)
        return t is None or time.perf_counter() - t >= self.timeout_s

    def sent(self, kind):
        self._sent[kind] = time.perf_counter()

    def frame_taken(self, *args):
        self._sent['frame'] = None

    def task_taken(self, name, *args):
        self._sent[('task', name)] = None


class VideoThread(QThread):
    """
    Qt coordinator of the video pipeline for one camera.

    It owns the capture worker, the ``MainChain`` (tracker inline, on its own
    thread), the recorder, the frame log, optional extra ``ProcessWorker``s,
    and a throttled display: at ``display_fps`` (default 60 Hz) it emits the
    newest processed frame on ``frame_processed``, but only once the GUI
    thread has taken the previous one.  So the display never builds up a
    backlog in the Qt queue: after the GUI thread was busy it shows the newest
    frame, not the ones it missed.  The pipeline never waits for the GUI.

    ``fps`` is the frame rate the camera actually delivers: the rate the
    source reports at first, then the measured rate (from capture times) once
    it is known, about a second after the start.  A camera can deliver less
    than it was asked for (a FLIR camera limited by its exposure time still
    reports the requested rate); then ``fps_measured`` is emitted and a
    warning printed.  The main chain's time budget and the recording frame
    rate follow ``fps``.

    Every processed frame is logged in ``frame_log`` (ids, clocks, step times,
    tracker output), which ``append_to_file`` saves.

    The main chain is: tracker -> ``kinematics`` (an ``Observation`` per frame)
    -> any detectors/modules added with ``add_module``.  Observations are
    published on ``observations``; task logic added with ``add_task`` runs on
    them asynchronously and losslessly.  Events from detectors and tasks go to
    ``events`` (an ``EventSink``); ``EventRouter``/``VideoInterface`` post them
    to the state machine from the thread that produced them.  They are also
    re-emitted on ``event_emitted`` in the GUI thread, for displays.

    Signals:
        camera_error_signal (str): Emitted when there is an error with the camera.
        frame_processed (float, np.ndarray, tuple, object): wall-clock timestamp,
            display frame, tracked points and contour of the newest frame.
        event_emitted (object): an ``Event`` from a detector or task (queued to
            the GUI thread, one signal per event).
        task_updated (str, object): task name and its newest ``TaskOutput``,
            at most ``display_fps`` times per second (for plots and displays).
        fps_measured (float, float): measured and reported frame rate, emitted
            when the measured rate differs from the reported one by more than
            ``FPS_MISMATCH``.
    """
    FPS_MISMATCH = 0.03
    camera_error_signal = pyqtSignal(str)
    fps_measured = pyqtSignal(float, float)
    frame_processed = pyqtSignal(float, np.ndarray, tuple, object) # Emits timestamp, frame, points, and contour
    event_emitted = pyqtSignal(object)
    task_updated = pyqtSignal(str, object)

    def __init__(self, camera_index=0, mode='grayscale', tracking=False, debug=False, fps_limit=None,
                 loop=False, start_paused=False, replay=False, display_fps=60.0, merge_plan=None,
                 tracking_fps=None):
        """
        Args:
            camera_index (int or str or VideoSource): Index of the camera, path to a video file, or a VideoSource.
            mode (str): Type of image emitted: ['grayscale', 'binary']
                        Note that this does not affect the saved video.
            tracking (bool): Whether to track the largest dark object in the video.
            debug (bool): If True, prints debug information to console.
            fps_limit (float, optional): Maximum frame rate for file playback.
            loop (bool): Whether to loop video file playback.
            start_paused (bool): Whether to start paused (for file playback).
            replay (bool): Process every frame of a file in order, as fast as
                possible (deterministic offline analysis; see ``ReplaySource``).
            display_fps (float): Rate of ``frame_processed`` signals.
            merge_plan (dict, optional): Replay only: latest-value pairings
                recorded in a previous frame log (``pipeline.merge_plan_from_log``).
            tracking_fps (float, optional): Rate of the main chain (tracking,
                kinematics, detectors, tasks), if lower than the camera's;
                see ``set_tracking_fps``.  None: every frame.
        """
        super().__init__()
        self.camera_index = camera_index
        self.fps_limit = fps_limit
        self.loop = loop
        self.replay = replay
        self.display_fps = display_fps
        self._run_flag = True
        self.fps = None
        self.reported_fps = None
        self._tracking_fps_target = tracking_fps
        self._fps_warned = False
        # Display hand-off: a signal is emitted only after the GUI thread has
        # taken the previous one (see _DisplayAck).
        self._display_ack = _DisplayAck()
        self.frame_processed.connect(self._display_ack.frame_taken)
        self.task_updated.connect(self._display_ack.task_taken)
        self._mode = mode
        self.tracking = tracking
        self.recording_status = False  # Whether video recording is active
        self.filepath = None  # Path to save the video output, if any
        self.threshold = DEFAULT_BLACK_THRESHOLD  # Default threshold for detecting dark objects
        self.minarea = DEFAULT_MINIMUM_AREA  # Default minimum area of object to track
        self._paused = start_paused  # Start paused state
        self.debug = debug

        # Setup VideoSource
        if isinstance(self.camera_index, VideoSource):
            self.video_source = self.camera_index
        else:
            self.video_source = CV2VideoSource(self.camera_index)
        is_file = isinstance(self.camera_index, str) or replay or \
            isinstance(getattr(self.video_source, 'target', None), str)

        self.result_bus = ResultBus()
        self._result_ready_event = threading.Event()
        self.process_workers = []   # additional (asynchronous) ProcessWorkers

        # Main chain: tracker inline
        self.contour_tracker = ContourTracker(self.threshold, self.minarea, tracking=self.tracking)
        self.contour_tracker.mode = self._mode
        self.tracker_module = Tracker(self.contour_tracker, name='contour_tracker')
        self.frame_log = FrameLog()
        self._chain_sub = self.result_bus.subscribe('capture', maxsize=2)
        self.chain = MainChain(self._chain_sub, name='main', mode='replay' if replay else 'live',
                               frame_log=self.frame_log, merge_plan=merge_plan)
        self.chain.add(self.tracker_module)
        self.kinematics = self.chain.add(Kinematics(source=self.tracker_module.name))
        self.observations = Topic('observations')
        self.events = EventSink()
        self.events.add_listener(self.event_emitted.emit)
        self.tasks: Dict[str, dict] = {}   # name -> {'task', 'conn', 'log'}
        # (cx, cy) of the last tracked frames: newest with read(), of a given frame with at()
        self.tracker_center = LatestHistory()
        self.chain.add_sink(self._publish_tracker_result)
        self.chain.add_sink(self._publish_observation)

        # Setup record worker
        self.record_worker = RecordWorker(bus=self.result_bus, subscribe_to='capture')
        self.recorders: Dict[str, RecordWorker] = {}   # extra recorders (add_recorder)
        self._recorder_threads: List[threading.Thread] = []

        # Setup capture worker
        if is_file:
            self.capture_worker = FileCaptureWorker(
                video_source=self.video_source,
                publish_to_bus=self.result_bus,
                fps_limit=0.0 if replay else self.fps_limit,   # 0: no pacing
                loop=self.loop,
                paused=self._paused
            )
        else:
            self.capture_worker = CaptureWorker(
                video_source=self.video_source,
                publish_to_bus=self.result_bus
            )

        self._capture_thread = None
        self._process_threads = []
        self._record_thread = None

    # -- main-chain wiring -----------------------------------------------------

    def _publish_tracker_result(self, packet):
        """Sink: republish the tracker output on the ResultBus for ProcessWorkers."""
        out = packet.results.get(self.tracker_module.name)
        if out is None:
            return
        f = packet.frame
        c = out.get('crop_center')
        if c is not None:
            self.tracker_center.write(c, f.frame_id, f.t_capture_ns)
        self.result_bus.publish(WorkerResult(
            f.wall_time, out, self.tracker_module.name, frame_id=f.frame_id,
            meta={'t_capture_ns': f.t_capture_ns, 't_capture_source': f.t_capture_source,
                  't_arrival_ns': f.t_arrival_ns, 'camera_frame_id': f.camera_frame_id,
                  'hw_timestamp_ns': f.hw_timestamp_ns}))

    def _publish_observation(self, packet):
        """Sink: events of this frame to the event sink, the Observation to the tasks."""
        if packet.events:
            self.events.emit(packet.events)
        obs = packet.results.get(self.kinematics.name)
        if isinstance(obs, Observation):
            self.observations.publish(obs)

    def update_module(self, name, **params):
        """Change an inline module's parameters: now if the chain is not running,
        else at the next frame boundary (thread-safe)."""
        if self.chain.running:
            self.chain.update(name, **params)
        else:
            self.chain.module(name).update(**params)

    def _update_tracker(self, **params):
        self.update_module(self.tracker_module.name, **params)

    def set_tracking_fps(self, fps):
        """
        Run the main chain (tracking, kinematics, detectors, tasks) at about
        *fps* instead of the camera rate; None or 0: every frame.

        The chain processes every k-th frame (``frame_id % k == 0``, k =
        round(camera fps / fps), at least 1), so the processed frames stay
        evenly spaced: on a 210 fps camera, 50 gives k = 4 (52.5 fps) and 70
        gives k = 3 (60 is halfway: 3 at 209.9 fps).  k follows the measured camera rate.  Recorders still get
        every captured frame.  ``tracking_fps`` is the rate actually used.
        Anything counted in frames (the kinematics smoothing window, a
        detector's dwell in frames) then spans k times longer.
        """
        self._tracking_fps_target = fps
        self._apply_tracking_rate(force=True)

    def _apply_tracking_rate(self, force=False):
        target, fps = self._tracking_fps_target, self.fps
        current = self.chain.process_every
        k = 1
        if target and fps:
            ratio = fps / float(target)
            k = max(1, int(round(ratio)))
            # Hysteresis: 210 / 60 = 3.5 must not flip between 3 and 4 as the
            # measured rate moves a little; keep k unless clearly off.
            if not force and current > 1 and abs(ratio - current) < 0.6:
                k = current
        if k != current:
            self.chain.process_every = k

    @property
    def process_every(self) -> int:
        """The main chain processes every ``process_every``-th frame."""
        return self.chain.process_every

    @property
    def tracking_fps(self):
        """Rate of the main chain (camera fps / ``process_every``); None before the start."""
        return self.fps / self.chain.process_every if self.fps else None

    def set_kinematics(self, **params):
        """``smoothing_window``, ``dt_mode`` ('timestamp'/'nominal'), ``fps``, ``reset=True``."""
        self.update_module(self.kinematics.name, **params)

    def add_module(self, module):
        """Add an inline module (detector, control mapper, ...) at the end of the main chain."""
        return self.chain.add(module)

    def add_task(self, task: TaskLogic, capacity: int = 100_000, lag_warning_ms: float = 20.0,
                 control_output: Optional[LatestValue] = None):
        """
        Run *task* on every ``Observation``, in order, on its own thread (async lossless).

        Its events go to ``events``; its ``vars`` to a per-task log (one row per
        observation, keyed by frame_id); its newest output to ``task_updated``.
        Non-empty ``TaskOutput.control`` dicts are written to *control_output*
        (e.g. ``StreamingSoundPlayer.steering``) with the observation's
        frame_id and capture time.  Add tasks before ``start()`` so no
        observation is missed.
        """
        if task.name in self.tasks:
            raise ValueError(f"duplicate task name '{task.name}'")
        if self.replay:
            lag_warning_ms = float('inf')   # capture times are on the recording's clock
        conn = AsyncLossless(_TaskModule(task), self.observations, name=task.name,
                             capacity=capacity, lag_warning_ms=lag_warning_ms)
        log = FrameLog()
        entry = {'task': task, 'conn': conn, 'log': log, 'last_seq': 0}

        def on_output(out, log=log):
            if out.control and control_output is not None:
                control_output.write(dict(out.control), out.frame_id, out.t_capture_ns)
            if out.events:
                self.events.emit(out.events)
            row = {'frame_id': out.frame_id, 't_capture_ns': out.t_capture_ns}
            if out.events:
                row['events'] = len(out.events)
            row.update(out.vars)
            log.log(row)

        conn.output.subscribe_callback(on_output)
        self.tasks[task.name] = entry
        if self.isRunning() and self._run_flag:
            log.start()
            conn.start()
        return conn

    def add_recorder(self, name, select=None, transform=None, subscribe_to='capture', **kw):
        """
        An extra ``RecordWorker`` on the raw captured frames, started and stopped
        with this thread.  E.g. a 210 fps crop next to the default recorder::

            crop = vt.add_recorder('crop', transform=CropTransform(480, vt.tracker_center))
            crop.start_recording(path, fps=210)

        and a 30 fps copy: ``vt.record_worker.select = EveryNth(7)``.
        """
        if name in self.recorders:
            raise ValueError(f"duplicate recorder name '{name}'")
        rec = RecordWorker(bus=self.result_bus, subscribe_to=subscribe_to, name=name,
                           select=select, transform=transform, **kw)
        self.recorders[name] = rec
        if self.isRunning() and self._run_flag:
            t = threading.Thread(target=rec.run, daemon=True, name=f'recorder:{name}')
            self._recorder_threads.append(t)
            t.start()
        return rec

    def task_output(self, name):
        """Newest ``TaskOutput`` of task *name* (a ``Latest`` with frame and age), or None."""
        return self.tasks[name]['conn'].value.read()

    # -- parameters ----------------------------------------------------------

    @property
    def mask_coords(self):
        return self.contour_tracker.mask_coords

    @property
    def paused(self) -> bool:
        if hasattr(self, 'capture_worker'):
            return getattr(self.capture_worker, 'paused', False)
        return self._paused

    @paused.setter
    def paused(self, value: bool):
        self._paused = value
        if hasattr(self, 'capture_worker'):
            self.capture_worker.paused = value

    @property
    def mask_enabled(self):
        return self.contour_tracker.mask_enabled

    def set_threshold(self, threshold):
        self.threshold = threshold
        self._update_tracker(threshold=threshold)

    def set_minarea(self, minarea):
        self.minarea = minarea
        self._update_tracker(minarea=minarea)

    def set_circular_mask(self, coords):
        if len(coords) != 3:
            raise ValueError("Circular mask requires exactly 3 coordinates: [center_x, center_y, radius]")
        self._update_tracker(mask=('circular', list(coords)))
        if self.debug:
            center_x, center_y, radius = coords
            print(f"Circular MASK set: center ({center_x}, {center_y}), radius {radius}")

    def set_rectangular_mask(self, coords):
        if len(coords) != 4:
            raise ValueError("Rectangular mask requires exactly 4 coordinates: [x1, y1, x2, y2]")
        self._update_tracker(mask=('rectangular', list(coords)))
        if self.debug:
            x1, y1, x2, y2 = coords
            print(f"Rectangular MASK set: ({x1}, {y1}) to ({x2}, {y2})")

    def set_rectangular_mask_from_center(self, center_x, center_y, width, height):
        half_width = width // 2
        half_height = height // 2
        x1 = max(0, center_x - half_width)
        y1 = max(0, center_y - half_height)
        x2 = center_x + half_width
        y2 = center_y + half_height
        self.set_rectangular_mask([x1, y1, x2, y2])

    def disable_mask(self):
        self._update_tracker(mask=None)
        if self.debug:
            print("MASK masking disabled")

    def get_mask(self):
        ct = self.contour_tracker
        if not ct.mask_enabled or ct.mask_coords is None:
            return None
        if len(ct.mask_coords) == 3:
            center_x, center_y, radius = ct.mask_coords
            return {'type': 'circular', 'coords': ct.mask_coords, 'center_x': center_x,
                    'center_y': center_y, 'radius': radius, 'enabled': ct.mask_enabled}
        elif len(ct.mask_coords) == 4:
            x1, y1, x2, y2 = ct.mask_coords
            return {'type': 'rectangular', 'coords': ct.mask_coords, 'x1': x1, 'y1': y1,
                    'x2': x2, 'y2': y2, 'enabled': ct.mask_enabled}
        return None

    @property
    def cap(self):
        if hasattr(self, 'video_source') and isinstance(self.video_source, CV2VideoSource):
            self.video_source.open()
            return self.video_source.cap
        return None

    @property
    def mode(self):
        return self.contour_tracker.mode

    @mode.setter
    def mode(self, mode_val):
        if mode_val not in ['grayscale', 'binary']:
            raise ValueError("Mode must be 'grayscale' or 'binary'.")
        self._mode = mode_val
        self._update_tracker(mode=mode_val)

    def set_mode(self, mode_val):
        self.mode = mode_val

    def add_process_worker(self, worker):
        """Register an additional ProcessWorker (runs asynchronously on its own thread)."""
        if worker.result_buffer is not None:
            worker.result_buffer.set_event(self._result_ready_event)
        self.process_workers.append(worker)
        if self.isRunning() and self._run_flag:
            t = threading.Thread(target=worker.run, daemon=True)
            self._process_threads.append(t)
            t.start()

    # -- tracking data (from the frame log) -------------------------------------

    def _log_column(self, name, dtype=None):
        if not self.tracking:
            return []
        v = self.frame_log.array(name)
        return v.tolist() if dtype is None else v.astype(dtype).tolist()

    @property
    def timestamps(self):
        """Wall-clock timestamps of the processed frames (tracking only)."""
        return self._log_column('wall_time')

    @property
    def frame_ids(self):
        return self._log_column('frame_id')

    @property
    def t_capture_ns(self):
        return self._log_column('t_capture_ns')

    @property
    def t_capture_source(self):
        return self._log_column('t_capture_source')

    @property
    def points(self):
        """``[[(x, y), ...]]``: the tracked centroid of every processed frame (tracking only)."""
        if not self.tracking:
            return []
        name = self.tracker_module.name
        xs, ys = self.frame_log.array(f'{name}.x'), self.frame_log.array(f'{name}.y')
        return [list(zip(xs.astype(int).tolist(), ys.astype(int).tolist()))] if len(xs) else []

    def initialize_camera(self):
        pass

    def start_recording(self, filepath=None, fps=None, encoder='h264_nvenc'):
        """Starts the video recording. This should be called after setting the output file."""
        if filepath is not None:
            self.filepath = filepath
            dir_path = os.path.dirname(self.filepath)
            if dir_path and not os.path.exists(dir_path):
                os.makedirs(dir_path)
            self.recording_status = True

            recording_fps = fps if fps is not None else (self.fps or getattr(self.capture_worker, 'fps', 0))
            if not recording_fps or recording_fps <= 0:
                recording_fps = RECORDING_FPS

            self.record_worker.start_recording(self.filepath, recording_fps, encoder)
            print(f"Video recording started: {self.filepath}")
        else:
            print("Video recording not started: No output file set.")

    def stop_recording(self):
        """Stops the video recording."""
        self.recording_status = False
        self.record_worker.stop_recording()
        print("Video recording stopped.")

    def initialize_video_writer(self, filepath):
        pass

    # -- running -----------------------------------------------------------------

    def _emit(self, timestamp, frame, points, contour, frame_id):
        if not self._display_ack.ready('frame'):
            return
        self._display_ack.sent('frame')
        probes.register_timestamp(timestamp, frame_id)
        probes.stamp('emit', frame_id)
        self.frame_processed.emit(timestamp, frame, points, contour)

    def _emit_newest(self, last_seq):
        """Emit the newest main-chain frame if it is new. Returns its sequence number."""
        item = self.chain.last_packet.read()
        if item is None or item.seq == last_seq:
            return last_seq
        if not self._display_ack.ready('frame'):
            return last_seq             # the GUI has not taken the previous one
        packet = item.value
        out = packet.results.get(self.tracker_module.name)
        if out is not None and out.get('frame') is not None and isinstance(out.get('points'), (tuple, list)):
            self._emit(packet.frame.wall_time, out['frame'], out['points'], out.get('contour'),
                       packet.frame_id)
        return item.seq

    def _emit_workers(self):
        """Emit the newest displayable result of each additional ProcessWorker."""
        for worker in self.process_workers:
            result, r = None, worker.result_buffer.try_read_result()
            while r is not None:
                result, r = r, worker.result_buffer.try_read_result()
            if result is None:
                continue
            data = result.data
            if data.get('frame') is not None and isinstance(data.get('points'), (tuple, list)):
                self._emit(result.timestamp, data['frame'], data['points'], data.get('contour'),
                           result.frame_id)

    def _emit_tasks(self):
        for name, t in self.tasks.items():
            item = t['conn'].value.read()
            if item is not None and item.seq != t['last_seq'] and self._display_ack.ready(('task', name)):
                t['last_seq'] = item.seq
                self._display_ack.sent(('task', name))
                self.task_updated.emit(name, item.value)

    def _update_fps(self):
        """Follow the measured frame rate (see the class docstring)."""
        measured = getattr(self.capture_worker, 'measured_fps', 0.0)
        if not measured or (self.fps and abs(measured - self.fps) <= 0.01 * self.fps):
            return
        self.fps = measured
        self.chain.fps = measured
        self._apply_tracking_rate()
        reported = self.reported_fps or 0.0
        if not self._fps_warned and abs(measured - reported) > self.FPS_MISMATCH * max(reported, 1e-9):
            self._fps_warned = True
            print(f"[VideoThread] WARNING: the camera delivers {measured:.1f} fps but reports "
                  f"{reported:.1f} fps (the requested rate?).  Using {measured:.1f} fps.  "
                  f"Check the exposure time and the camera's frame-rate limits.")
            self.fps_measured.emit(measured, reported)

    def _pipeline_idle(self) -> bool:
        return (self.chain.idle
                and all(t['conn'].idle for t in self.tasks.values())
                and all(w._subscription_queue.empty() and not w.is_processing for w in self.process_workers))

    def run(self):
        """Start the workers, emit the display at ``display_fps``, stop them on exit."""
        self._capture_thread = threading.Thread(target=self.capture_worker.run, daemon=True)
        self._capture_thread.start()

        if not self.capture_worker.ready_event.wait(timeout=5.0):
            self.camera_error_signal.emit("Timeout waiting for camera to initialize.")
            self._run_flag = False
            return
        if self.capture_worker.error_message:
            self.camera_error_signal.emit(self.capture_worker.error_message)
            self._run_flag = False
            return

        self.fps = self.reported_fps = self.capture_worker.fps
        self.chain.fps = self.fps
        self._apply_tracking_rate()
        self.frame_log.start()
        for t in self.tasks.values():
            t['log'].start()
            t['conn'].start()
        self.chain.start()
        self._process_threads = []
        for worker in self.process_workers:
            t = threading.Thread(target=worker.run, daemon=True)
            self._process_threads.append(t)
            t.start()
        self._record_thread = threading.Thread(target=self.record_worker.run, daemon=True)
        self._record_thread.start()
        for name, rec in self.recorders.items():
            t = threading.Thread(target=rec.run, daemon=True, name=f'recorder:{name}')
            self._recorder_threads.append(t)
            t.start()

        interval = 1.0 / self.display_fps if self.display_fps else 0.0
        last_seq = 0
        next_tick = time.perf_counter()
        while self._run_flag:
            next_tick += interval
            delay = next_tick - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            else:
                next_tick = time.perf_counter()
            last_seq = self._emit_newest(last_seq)
            self._emit_workers()
            self._emit_tasks()
            self._update_fps()
            if self.chain.error is not None:
                self.camera_error_signal.emit(f"Main chain stopped: {self.chain.error}")
                break
            # File playback finished and everything processed
            if isinstance(self.capture_worker, FileCaptureWorker) and not self._capture_thread.is_alive():
                if self._pipeline_idle():
                    time.sleep(0.02)
                    if self._pipeline_idle():
                        last_seq = self._emit_newest(last_seq)
                        self._emit_workers()
                        self._emit_tasks()
                        break
        self._run_flag = False

        # Shutdown: capture first, then consumers, so queued frames are processed
        self.capture_worker.stop()
        if self._capture_thread.is_alive():
            self._capture_thread.join(timeout=2.0)
        self.chain.stop()
        for t in self.tasks.values():   # lossless: drains its queue before stopping
            t['conn'].stop(timeout=5.0)
            t['log'].stop()
        for worker in self.process_workers:
            worker.stop()
        for t in self._process_threads:
            if t.is_alive():
                t.join(timeout=2.0)
        self.record_worker.stop()
        for rec in self.recorders.values():
            rec.stop()
        if self._record_thread.is_alive():
            self._record_thread.join(timeout=2.0)
        for t in self._recorder_threads:
            if t.is_alive():
                t.join(timeout=2.0)
        self.frame_log.stop()
        print("Video thread stopped and resources released.")

    def append_to_file(self, h5file):
        """
        Save tracking data to an HDF5 file.

        Creates ``/videoTracking`` with:
        - 'timestamps': wall-clock time of each processed frame (float)
        - 'centroid_x', 'centroid_y': tracked centroid (int; -1 when not found)
        - 'frame_id', 't_capture_ns', 't_capture_source': frame identity and
          capture clock (see phonotaxis/timing.py)
        - 'frameLog/': every column of the per-frame log (step times, etc.)
        - 'events/': every event from detectors and tasks (name, frame_id,
          t_capture_ns, t_onset_ns, source, t_emit_ns)
        - 'tasks/<name>/': each task's log (frame_id, t_capture_ns, its vars)
          and 'commands/' (frame_id, name, arguments as text)

        Raises:
            UserWarning: If no tracking data has been collected
            RuntimeError: If there's an error creating the HDF5 group or datasets
        """
        if not self.tracking or len(self.frame_log) == 0:
            raise UserWarning('No tracking data found. Make sure tracking was enabled (tracking=True).')
        try:
            cols = self.frame_log.arrays()
            name = self.tracker_module.name
            g = h5file.create_group('/videoTracking')
            g.create_dataset('timestamps', data=cols['wall_time'])
            g.create_dataset('centroid_x', data=cols.get(f'{name}.x', np.array([])).astype(int))
            g.create_dataset('centroid_y', data=cols.get(f'{name}.y', np.array([])).astype(int))
            # t_capture_ns is on the perf_counter clock; t_capture_source is a
            # CaptureClock code (0 camera, 1 host, 2 file, 3 sidecar; -1 unknown).
            g.create_dataset('frame_id', data=cols['frame_id'].astype(np.int64))
            g.create_dataset('t_capture_ns', data=cols['t_capture_ns'].astype(np.int64))
            g.create_dataset('t_capture_source', data=cols['t_capture_source'].astype(np.int8))
            self.frame_log.save(g.create_group('frameLog'))
            g.attrs['kinematics_dt_mode'] = self.kinematics.dt_mode
            g.attrs['kinematics_smoothing_window'] = self.kinematics.smoothing_window
            self.events.save(g.create_group('events'))
            if self.tasks:
                tg = g.create_group('tasks')
                for name, t in self.tasks.items():
                    sub = tg.create_group(name)
                    t['log'].save(sub)
                    _save_command_log(sub, t['task'].command_log)
            return g
        except Exception as e:
            raise RuntimeError(f'Error saving video tracking data to file: {str(e)}')

    def drop_counts(self) -> dict:
        """
        Frames lost or skipped at each point of the pipeline so far.

          'camera': frames the camera produced but never delivered (gaps in the
                    camera's frame counter), or None if the camera has no counter;
          'main_chain': frames the main chain skipped because a newer one was waiting
                    (frames left out on purpose by ``set_tracking_fps`` are
                    not counted: see ``chain.decimated``);
          'bus': overwritten items per subscription, by publisher name;
          'skipped': inputs skipped by latest_only ProcessWorkers, by worker name;
          'recorder': frames lost before being written to video;
          'frame_log': rows lost because the log writer fell behind.
        """
        cam = getattr(self.capture_worker, 'camera_drops', None)
        return {
            'camera': cam.dropped if cam is not None and cam.known else None,
            'main_chain': self.chain.skipped,
            'bus': self.result_bus.drop_counts(),
            'skipped': {w.name: getattr(w, 'skipped_count', 0) for w in self.process_workers},
            'recorder': self.record_worker.dropped_count,
            'recorders': {n: r.dropped_count for n, r in self.recorders.items()},
            'frame_log': self.frame_log.overflow,
            'tasks': {n: t['conn'].overflow for n, t in self.tasks.items()},
        }

    def stop(self):
        """Stops the video capture thread gracefully."""
        self._run_flag = False
        self.wait()



def _save_command_log(h5group, command_log):
    import h5py
    g = h5group.create_group('commands')
    g.create_dataset('frame_id', data=np.array([c[0] for c in command_log], dtype=np.int64))
    g.create_dataset('name', data=np.array([c[1] for c in command_log], dtype=object),
                     dtype=h5py.string_dtype())
    g.create_dataset('args', data=np.array([repr(c[2]) for c in command_log], dtype=object),
                     dtype=h5py.string_dtype())


class EventRouter(QObject):
    """
    Forward pipeline events (``Event``) to a state machine, bypassing the GUI thread.

    It owns the event numbering of a set of inputs: each input ``name``
    gives the events ``{name}in`` and ``{name}out``, numbered from
    ``event_offset`` in order (the ``StateMatrix`` convention).  Events whose
    names are not in the mapping are ignored, so several routers can listen
    to the same ``VideoThread``.

    Events are forwarded only while the state machine is active.  When the
    state machine becomes active, ``on_activated`` is called (zones use it to
    re-arm, so an animal already inside a zone at the start gives an ``in``).

    Delivery: by default each event is posted to the state machine from the
    pipeline thread that produced it (``StateMachine.post_event``, with the
    frame's capture time as the source time), without passing through the GUI
    thread.  With a threaded controller the state machine processes it on its
    control thread; otherwise in its own (GUI) thread's event loop.
    ``via_gui=True`` keeps the older path (``VideoThread.event_emitted``, a
    queued signal to this object, then ``process_input``).

    Usage (events from task logic, e.g. ``LocomotionTask`` emits ``Goalin``)::

        router = EventRouter(video_thread, inputs=['Goal'])
        router.connect_state_machine(controller.state_machine)
        arduino_offset = len(router.get_events())
    """

    def __init__(self, video_thread=None, inputs: Optional[List[str]] = None, event_offset: int = 0,
                 debug: bool = False, parent: Optional[QObject] = None, via_gui: bool = False):
        super().__init__(parent)
        self.via_gui = via_gui
        self.video_thread = video_thread
        self.debug = debug
        self.event_offset = event_offset
        self.state_machine = None
        self.event_mapping: Dict[str, int] = {}
        self._sm_was_active = False
        self.forwarded = 0
        self.events = {}
        self._number_inputs(inputs or [])
        if video_thread is not None and hasattr(video_thread, 'events'):
            if via_gui:
                video_thread.event_emitted.connect(self.on_event)
            else:
                video_thread.events.add_listener(self._post)

    def _number_inputs(self, inputs):
        self.events = {}
        i = self.event_offset
        for name in inputs:
            self.events[f'{name}in'] = i
            self.events[f'{name}out'] = i + 1
            i += 2

    def get_events(self) -> Dict[str, int]:
        """Event name -> index (two per input: '{name}in', '{name}out')."""
        return self.events.copy()

    def connect_state_machine(self, state_machine):
        self.state_machine = state_machine
        self.event_mapping = self.get_events()
        self._sm_was_active = False
        if hasattr(state_machine, 'stateChanged'):
            state_machine.stateChanged.connect(self._on_state_changed)

    def disconnect_state_machine(self):
        if self.state_machine is not None and hasattr(self.state_machine, 'stateChanged'):
            try:
                self.state_machine.stateChanged.disconnect(self._on_state_changed)
            except TypeError:
                pass
        self.state_machine = None
        self.event_mapping.clear()

    def _on_state_changed(self, _state):
        if self.state_machine is not None and self.state_machine.is_active and not self._sm_was_active:
            self._sm_was_active = True
            self.on_activated()

    def on_activated(self):
        """Called in the GUI thread when the state machine becomes active."""

    def _post(self, event):
        """EventSink listener: runs on the pipeline thread that emitted *event*."""
        sm = self.state_machine
        if sm is None:
            return
        if not sm.is_active:
            self._sm_was_active = False
            return
        idx = self.event_mapping.get(event.name)
        if idx is None:
            return
        probes.stamp('router', event.frame_id)
        self.forwarded += 1
        if hasattr(sm, 'post_event'):
            sm.post_event(idx, event.t_capture_ns, event.t_capture_source, event.frame_id)
        else:
            sm.process_input(idx)

    def on_event(self, event):
        """Slot for ``VideoThread.event_emitted`` (``via_gui=True``)."""
        sm = self.state_machine
        if sm is None:
            return
        if not sm.is_active:
            self._sm_was_active = False
            return
        idx = self.event_mapping.get(event.name)
        if idx is None:
            return
        if probes.enabled:
            probes.set_context(event.frame_id)
            probes.stamp('slot', event.frame_id)
        if self.debug:
            print(f"Event {event.name} (frame {event.frame_id}) -> state machine input {idx}")
        self.forwarded += 1
        if hasattr(sm, 'post_event'):
            sm.post_event(idx, event.t_capture_ns, event.t_capture_source, event.frame_id)
        else:
            sm.process_input(idx)


class VideoInterface(EventRouter):
    """
    Zone events for the state machine: ``{zone}in`` / ``{zone}out``.

    With a ``VideoThread`` the zones are evaluated by a ``ZoneDetector`` in
    the main chain, on every processed frame and in capture time, and the
    events reach this object through ``VideoThread.event_emitted``.  The
    display rate no longer limits zone detection.

    Without a video thread (or when calling ``on_frame_processed``
    yourself), zones are evaluated on the points passed to
    ``on_frame_processed``, as before.

    Zone types:
    - circular: (center_x, center_y, radius)
    - rectangular: (x1, y1, x2, y2)

    Usage:
        interface = VideoInterface(
            video_thread=video_thread,
            zones={'init_zone': ('circular', (320, 240, 40))},
            min_dwell_s=0.0)
        interface.connect_state_machine(state_machine)
    """

    _instances = 0

    def __init__(self,
                 video_thread: Optional[VideoThread] = None,
                 zones: Optional[Dict[str, Tuple[str, tuple]]] = None,
                 event_offset: int = 0,
                 debug: bool = False,
                 parent: Optional[QObject] = None,
                 min_dwell_s: float = 0.0,
                 via_gui: bool = False):
        """
        Args:
            video_thread: VideoThread whose main chain evaluates the zones.
            zones: ``{name: (zone_type, coordinates)}``, e.g.
                ``{'init_zone': ('circular', (320, 240, 40)),
                'left_port': ('rectangular', (100, 100, 200, 300))}``.
            event_offset: index of the first event (when other inputs come first).
            debug: print events.
            parent: parent QObject.
            min_dwell_s: time the centroid must stay inside (and outside) a
                zone before the edge is emitted (capture time; default 0).
            via_gui: deliver events through the GUI thread (see ``EventRouter``).
        """
        uses_chain = video_thread is not None and hasattr(video_thread, 'chain')
        super().__init__(video_thread if uses_chain else None, [], event_offset, debug, parent,
                         via_gui=via_gui)
        self.zones = {}
        self.previous_zone_states = {}
        self.detector = None
        if uses_chain:
            VideoInterface._instances += 1
            name = 'zones' if not video_thread.chain.has_module('zones') else f'zones{VideoInterface._instances}'
            self.detector = ZoneDetector(min_dwell_s=min_dwell_s, source=video_thread.kinematics.name,
                                         name=name)
        self._local_detector = ZoneDetector(min_dwell_s=min_dwell_s, source='', name='zones')
        self.video_thread = video_thread
        for zone_name, (zone_type, coords) in (zones or {}).items():
            self.add_zone(zone_name, zone_type, coords)
        # Event numbering is fixed at construction (zones added later are
        # evaluated but have no state-machine event).
        self._number_inputs(list(self.zones))
        if uses_chain:
            video_thread.add_module(self.detector)
        if self.debug:
            print(f"VideoInterface initialized with {len(self.zones)} zones")
            print(f"Events: {self.events}")

    def _detector_update(self, **params):
        if self.detector is not None:
            self.video_thread.update_module(self.detector.name, **params) \
                if self.video_thread.chain.has_module(self.detector.name) else self.detector.update(**params)
        self._local_detector.update(**params)

    def add_zone(self, zone_name: str, zone_type: str, coords: tuple):
        """
        Add (or move) a zone.

        Args:
            zone_name: Name of the zone (e.g., 'init_zone', 'left_port')
            zone_type: 'circular' or 'rectangular'
            coords: (center_x, center_y, radius) or (x1, y1, x2, y2)

        Raises:
            ValueError: If zone_type is invalid or coordinates are malformed
        """
        check_zone(zone_type, coords)
        self.zones[zone_name] = {'type': zone_type, 'coords': coords}
        if zone_name not in self.previous_zone_states:
            self.previous_zone_states[zone_name] = False
        self._detector_update(add_zone=(zone_name, zone_type, tuple(coords)))
        if self.debug:
            print(f"Added {zone_type} zone '{zone_name}' with coords {coords}")

    def remove_zone(self, zone_name: str):
        """Stop monitoring *zone_name*."""
        if zone_name in self.zones:
            del self.zones[zone_name]
            self.previous_zone_states.pop(zone_name, None)
            self._detector_update(remove_zone=zone_name)
            if self.debug:
                print(f"Removed zone '{zone_name}'")

    def on_activated(self):
        self._detector_update(rearm=True)

    def point_in_zone(self, point: Tuple[int, int], zone_name: str) -> bool:
        """True if *point* (x, y) is inside zone *zone_name* (negative coordinates: never)."""
        zone = self.zones.get(zone_name)
        if zone is None:
            return False
        return point_in_zone(point[0], point[1], zone['type'], zone['coords'])

    def on_frame_processed(self, timestamp: float, frame: np.ndarray, points: Tuple, *args):
        """
        Evaluate the zones on *points* (only without a video thread's main chain;
        with one, zones are evaluated in the chain and this does nothing).
        """
        if self.detector is not None:
            return
        sm = self.state_machine
        if not sm or not sm.is_active:
            self._sm_was_active = False
            return
        if not self._sm_was_active:
            self._sm_was_active = True
            self._local_detector.update(rearm=True)
        frame_id = -1
        if probes.enabled:
            frame_id = probes.frame_for_timestamp(timestamp)
            probes.set_context(frame_id)
            probes.stamp('slot', frame_id)
        if not points:
            return
        x, y = points[0]
        obs = Observation(frame_id if frame_id is not None else -1, int(timestamp * 1e9),
                          x=float(x), y=float(y), valid=bool(x >= 0 and y >= 0))
        for ev in self._local_detector.process(obs):
            idx = self.event_mapping.get(ev.name)
            if idx is not None:
                if self.debug:
                    print(f"Zone event {ev.name} at {points[0]}, triggering event {idx}")
                sm.process_input(idx)
        self.previous_zone_states.update(self._local_detector.inside())

    def zone_states(self) -> Dict[str, bool]:
        """Current (debounced) inside/outside state of each zone."""
        if self.detector is not None:
            return self.detector.inside()
        return self._local_detector.inside()

    def get_zone_info(self, zone_name: str) -> Optional[Dict]:
        """Zone dict ``{'type', 'coords'}`` or None."""
        return self.zones.get(zone_name)

    def get_all_zones(self) -> Dict[str, Dict]:
        return self.zones.copy()

    def is_point_in_any_zone(self, point: Tuple[int, int]) -> List[str]:
        """Names of the zones containing *point*."""
        return [z for z in self.zones if self.point_in_zone(point, z)]


# -- For testing purposes --
class VideoThreadBlackDetect(VideoThread):
    """
    A specialized video thread that detects black screens and triggers a signal.
    Inherits from VideoThread to reuse camera handling and video processing.
    """
    black_screen_detected_signal = pyqtSignal()
    
    def __init__(self, camera_index=0, save_to=None, threshold=DEFAULT_BLACK_THRESHOLD):
        super().__init__(camera_index, save_to)
        self.black_threshold = threshold

    def process_frame(self, frame):
        # Check if the screen is mostly black
        avg_intensity = np.mean(frame)
        if avg_intensity < self.black_threshold:
            self.black_screen_detected_signal.emit()
        return (frame, (), None)  # Return the frame, empty points tuple, and no contour


def count_video_frames(video_path):
    """
    Manually count frames by reading through the entire video.
    This is slower but works with any video format.
    """
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return 0
    
    frame_count = 0
    while True:
        ret, _ = cap.read()
        if not ret:
            break
        frame_count += 1
    
    cap.release()
    return frame_count