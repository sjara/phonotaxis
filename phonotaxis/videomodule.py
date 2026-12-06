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
from .pipeline import FrameLog, MainChain
from .modules import Tracker
from .resultbus import ResultBus, WorkerResult, SharedBuffer
from .videosource import VideoSource, CV2VideoSource
from .timing import probes

# --- Configuration ---
#FOURCC_CODEC = cv2.VideoWriter_fourcc(*'XVID')  # Codec for AVI files. 'MP4V' for .mp4
FOURCC_CODEC = cv2.VideoWriter_fourcc(*'MP4V')  # Codec for AVI files. 'MP4V' for .mp4
RECORDING_FPS = 60  # Desired FPS for the output video. Can be adjusted or derived from camera.
DEFAULT_BLACK_THRESHOLD = 128  # Trigger sound when average pixel intensity is less than this
DEFAULT_MINIMUM_AREA = 4000  # Minimum area of the largest contour to consider it significant

class VideoThread(QThread):
    """
    Qt coordinator of the video pipeline for one camera.

    It owns the capture worker, the ``MainChain`` (tracker inline, on its own
    thread), the recorder, the frame log, optional extra ``ProcessWorker``s,
    and a throttled display: at ``display_fps`` (default 60 Hz) it emits the
    newest processed frame on ``frame_processed``.  The display can never build
    up a backlog in the Qt queue, and the pipeline never waits for the GUI.

    Every processed frame is logged in ``frame_log`` (ids, clocks, step times,
    tracker output), which ``append_to_file`` saves.

    Signals:
        camera_error_signal (str): Emitted when there is an error with the camera.
        frame_processed (float, np.ndarray, tuple, object): wall-clock timestamp,
            display frame, tracked points and contour of the newest frame.
    """
    camera_error_signal = pyqtSignal(str)
    frame_processed = pyqtSignal(float, np.ndarray, tuple, object) # Emits timestamp, frame, points, and contour

    def __init__(self, camera_index=0, mode='grayscale', tracking=False, debug=False, fps_limit=None,
                 loop=False, start_paused=False, replay=False, display_fps=60.0, merge_plan=None):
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
        """
        super().__init__()
        self.camera_index = camera_index
        self.fps_limit = fps_limit
        self.loop = loop
        self.replay = replay
        self.display_fps = display_fps
        self._run_flag = True
        self.fps = None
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
        self.chain.add_sink(self._publish_tracker_result)

        # Setup record worker
        self.record_worker = RecordWorker(bus=self.result_bus, subscribe_to='capture')

        # Setup capture worker
        if is_file:
            self.capture_worker = FileCaptureWorker(
                video_source=self.video_source,
                publish_to_bus=self.result_bus,
                fps_limit=None if replay else self.fps_limit,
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
        self.result_bus.publish(WorkerResult(
            f.wall_time, out, self.tracker_module.name, frame_id=f.frame_id,
            meta={'t_capture_ns': f.t_capture_ns, 't_capture_source': f.t_capture_source,
                  't_arrival_ns': f.t_arrival_ns, 'camera_frame_id': f.camera_frame_id,
                  'hw_timestamp_ns': f.hw_timestamp_ns}))

    def _update_tracker(self, **params):
        """Apply now if the chain is not running, else at the next frame boundary."""
        if self.chain.running:
            self.chain.update(self.tracker_module.name, **params)
        else:
            self.tracker_module.update(**params)

    def add_module(self, module):
        """Add an inline module to the main chain (after the tracker)."""
        return self.chain.add(module)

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

            recording_fps = fps if fps is not None else getattr(self.capture_worker, 'fps', RECORDING_FPS)
            if recording_fps <= 0:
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
        probes.register_timestamp(timestamp, frame_id)
        probes.stamp('emit', frame_id)
        self.frame_processed.emit(timestamp, frame, points, contour)

    def _emit_newest(self, last_seq):
        """Emit the newest main-chain frame if it is new. Returns its sequence number."""
        item = self.chain.last_packet.read()
        if item is None or item.seq == last_seq:
            return last_seq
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

    def _pipeline_idle(self) -> bool:
        return (self.chain.idle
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

        self.fps = self.capture_worker.fps
        self.chain.fps = self.fps
        self.frame_log.start()
        self.chain.start()
        self._process_threads = []
        for worker in self.process_workers:
            t = threading.Thread(target=worker.run, daemon=True)
            self._process_threads.append(t)
            t.start()
        self._record_thread = threading.Thread(target=self.record_worker.run, daemon=True)
        self._record_thread.start()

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
                        break
        self._run_flag = False

        # Shutdown: capture first, then consumers, so queued frames are processed
        self.capture_worker.stop()
        if self._capture_thread.is_alive():
            self._capture_thread.join(timeout=2.0)
        self.chain.stop()
        for worker in self.process_workers:
            worker.stop()
        for t in self._process_threads:
            if t.is_alive():
                t.join(timeout=2.0)
        self.record_worker.stop()
        if self._record_thread.is_alive():
            self._record_thread.join(timeout=2.0)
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
            return g
        except Exception as e:
            raise RuntimeError(f'Error saving video tracking data to file: {str(e)}')

    def drop_counts(self) -> dict:
        """
        Frames lost or skipped at each point of the pipeline so far.

          'camera': frames the camera produced but never delivered (gaps in the
                    camera's frame counter), or None if the camera has no counter;
          'main_chain': frames the main chain skipped because a newer one was waiting;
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
            'frame_log': self.frame_log.overflow,
        }

    def stop(self):
        """Stops the video capture thread gracefully."""
        self._run_flag = False
        self.wait()



class VideoInterface(QObject):
    """
    Interface between video events and state machine.
    
    This class manages the connection between video-based events (e.g., ROI entry/exit,
    zone crossings) and state machine events, providing:
    
    - Event mapping: translates video detections to state machine events
    - Zone monitoring: tracks when tracked objects enter/exit defined zones
    - Named access: uses human-readable names for zones
    - Flexible configuration: supports multiple zones with different shapes
    
    The interface creates a consistent event structure:
    - Input events: '{zone_name}in' (object entered zone)
                   '{zone_name}out' (object exited zone)
    
    Zone types supported:
    - Circular zones: defined by (center_x, center_y, radius)
    - Rectangular zones: defined by (x1, y1, x2, y2) or center + dimensions
    
    Usage:
        interface = VideoInterface(
            video_thread=video_thread,
            zones={'init_zone': ('circular', (320, 240, 40))}
        )
        interface.connect_state_machine(state_machine)
        video_thread.frame_processed.connect(interface.on_frame_processed)
    
    The interface monitors the video thread's frame_processed signal and generates
    state machine events when tracked objects cross zone boundaries.
    """
    
    def __init__(self,
                 video_thread: VideoThread,
                 zones: Optional[Dict[str, Tuple[str, tuple]]] = None,
                 event_offset: int = 0,
                 debug: bool = False,
                 parent: Optional[QObject] = None):
        """
        Initialize the video interface.
        
        Args:
            video_thread: VideoThread instance to monitor for video events
            zones: Dictionary mapping zone names to zone specifications.
                  Each zone is specified as: (zone_type, coordinates)
                  - For circular zones: ('circular', (center_x, center_y, radius))
                  - For rectangular zones: ('rectangular', (x1, y1, x2, y2))
                  Example: {'init_zone': ('circular', (320, 240, 40)),
                           'left_port': ('rectangular', (100, 100, 200, 300))}
            event_offset: Starting index for event numbering (default 0).
                         Use this when combining with other input sources to avoid
                         event index collisions.
            debug: Enable debug output
            parent: Parent QObject
        """
        super().__init__(parent)
        
        self.video_thread = video_thread
        self.debug = debug
        
        # Initialize zones and tracking state
        self.zones = {}
        self.previous_zone_states = {}  # Initialize before adding zones
        
        # State machine reference
        self.state_machine = None
        self.event_mapping: Dict[str, int] = {}
        
        # Add zones if provided
        if zones is not None:
            for zone_name, (zone_type, coords) in zones.items():
                self.add_zone(zone_name, zone_type, coords)
        
        # Create event mapping: each zone gets 'in' and 'out' events
        self.events = {}
        event_index = event_offset  # Start from the provided offset
        for zone_name in self.zones.keys():
            self.events[f'{zone_name}in'] = event_index
            event_index += 1
            self.events[f'{zone_name}out'] = event_index
            event_index += 1
        
        # Connect to video thread's frame_processed signal
        if self.video_thread is not None:
            self.video_thread.frame_processed.connect(self.on_frame_processed)
            
        if self.debug:
            print(f"VideoInterface initialized with {len(self.zones)} zones")
            print(f"Events: {self.events}")
    
    def add_zone(self, zone_name: str, zone_type: str, coords: tuple):
        """
        Add a zone for monitoring.
        
        Args:
            zone_name: Name of the zone (e.g., 'init_zone', 'left_port')
            zone_type: Type of zone ('circular' or 'rectangular')
            coords: Coordinates defining the zone
                   - For circular: (center_x, center_y, radius)
                   - For rectangular: (x1, y1, x2, y2)
        
        Raises:
            ValueError: If zone_type is invalid or coordinates are malformed
        """
        if zone_type not in ['circular', 'rectangular']:
            raise ValueError(f"Invalid zone type '{zone_type}'. Must be 'circular' or 'rectangular'")
        
        if zone_type == 'circular':
            if len(coords) != 3:
                raise ValueError(f"Circular zone requires 3 coordinates (center_x, center_y, radius), got {len(coords)}")
        elif zone_type == 'rectangular':
            if len(coords) != 4:
                raise ValueError(f"Rectangular zone requires 4 coordinates (x1, y1, x2, y2), got {len(coords)}")
        
        self.zones[zone_name] = {
            'type': zone_type,
            'coords': coords
        }
        
        # Initialize previous state
        if zone_name not in self.previous_zone_states:
            self.previous_zone_states[zone_name] = False
        
        if self.debug:
            print(f"Added {zone_type} zone '{zone_name}' with coords {coords}")
    
    def remove_zone(self, zone_name: str):
        """
        Remove a zone from monitoring.
        
        Args:
            zone_name: Name of the zone to remove
        """
        if zone_name in self.zones:
            del self.zones[zone_name]
            del self.previous_zone_states[zone_name]
            if self.debug:
                print(f"Removed zone '{zone_name}'")
    
    def get_events(self) -> Dict[str, int]:
        """
        Get the event mapping created by this interface.
        
        Returns:
            Dictionary mapping event names to sequential indices.
            Each zone creates two events: '{zone}in' and '{zone}out'.
        """
        return self.events.copy()
    
    def connect_state_machine(self, state_machine):
        """
        Connect the interface to a state machine.
        
        This establishes bidirectional communication where video zone crossings
        trigger state machine events.
        
        Args:
            state_machine: StateMachine instance to connect to
        """
        self.state_machine = state_machine
        self.event_mapping = self.get_events()
        
        if self.debug:
            print(f"Connected to state machine with {len(self.event_mapping)} events")
    
    def disconnect_state_machine(self):
        """Disconnect from the current state machine."""
        self.state_machine = None
        self.event_mapping.clear()
        
        if self.debug:
            print("Disconnected from state machine")
    
    def point_in_zone(self, point: Tuple[int, int], zone_name: str) -> bool:
        """
        Check if a point is inside a zone.
        
        Args:
            point: (x, y) coordinates of the point
            zone_name: Name of the zone to check
        
        Returns:
            True if point is inside the zone, False otherwise
        """
        if zone_name not in self.zones:
            return False
        
        zone = self.zones[zone_name]
        x, y = point
        
        # Handle invalid points (from tracking failures)
        if x < 0 or y < 0:
            return False
        
        if zone['type'] == 'circular':
            center_x, center_y, radius = zone['coords']
            distance = np.sqrt((x - center_x)**2 + (y - center_y)**2)
            return distance <= radius
        
        elif zone['type'] == 'rectangular':
            x1, y1, x2, y2 = zone['coords']
            return x1 <= x <= x2 and y1 <= y <= y2
        
        return False
    
    def on_frame_processed(self, timestamp: float, frame: np.ndarray, points: Tuple):
        """
        Handle frame processed signal from video thread.
        
        This is the main callback that checks for zone crossings and generates
        state machine events. Called automatically when connected to video thread.
        
        Args:
            timestamp: Frame timestamp
            frame: Processed video frame (not used, but kept for signal compatibility)
            points: Tuple of tracked points, typically (centroid,)
        
        Note that the signal may have additional parameters not used here.
        """
        if not self.state_machine or not self.state_machine.is_active:
            return
        if probes.enabled:
            frame_id = probes.frame_for_timestamp(timestamp)
            probes.set_context(frame_id)
            probes.stamp('slot', frame_id)

        # Only process if we have valid tracking data
        if not points or len(points) == 0:
            return
        
        # Get the first tracked point (typically the centroid)
        tracked_point = points[0]
        
        # Check each zone for entry/exit
        for zone_name in self.zones.keys():
            is_in_zone = self.point_in_zone(tracked_point, zone_name)
            was_in_zone = self.previous_zone_states[zone_name]
            
            # Detect rising edge (entered zone)
            if is_in_zone and not was_in_zone:
                event_name = f'{zone_name}in'
                if event_name in self.event_mapping:
                    event_index = self.event_mapping[event_name]
                    if self.debug:
                        print(f"Zone entry detected: {zone_name} at {tracked_point}, triggering event {event_index}")
                    self.state_machine.process_input(event_index)
            
            # Detect falling edge (exited zone)
            elif not is_in_zone and was_in_zone:
                event_name = f'{zone_name}out'
                if event_name in self.event_mapping:
                    event_index = self.event_mapping[event_name]
                    if self.debug:
                        print(f"Zone exit detected: {zone_name} at {tracked_point}, triggering event {event_index}")
                    self.state_machine.process_input(event_index)
            
            # Update previous state
            self.previous_zone_states[zone_name] = is_in_zone
    
    def get_zone_info(self, zone_name: str) -> Optional[Dict]:
        """
        Get information about a specific zone.
        
        Args:
            zone_name: Name of the zone
        
        Returns:
            Dictionary with zone information or None if zone doesn't exist
        """
        return self.zones.get(zone_name)
    
    def get_all_zones(self) -> Dict[str, Dict]:
        """
        Get information about all zones.
        
        Returns:
            Dictionary mapping zone names to zone information
        """
        return self.zones.copy()
    
    def is_point_in_any_zone(self, point: Tuple[int, int]) -> List[str]:
        """
        Check which zones contain a given point.
        
        Args:
            point: (x, y) coordinates to check
        
        Returns:
            List of zone names that contain the point
        """
        zones_containing_point = []
        for zone_name in self.zones.keys():
            if self.point_in_zone(point, zone_name):
                zones_containing_point.append(zone_name)
        return zones_containing_point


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