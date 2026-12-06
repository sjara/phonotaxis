import cv2
import numpy as np
from dataclasses import dataclass
from typing import Optional, Tuple, Union

from .timing import now_ns


@dataclass
class FrameInfo:
    """
    One frame read from a ``VideoSource``, with whatever metadata it provides.

    Attributes:
        ok: True if a frame was read.
        image: The frame (None if not ok).
        t_arrival_ns: Host ``now_ns()`` when the read returned. Always present.
        hw_timestamp_ns: Camera-clock timestamp in ns, if the camera provides one.
        camera_frame_id: The camera's own frame counter, if provided.
        source_index: Frame index within a video file, if reading a file.
    """
    ok: bool
    image: Optional[np.ndarray]
    t_arrival_ns: int
    hw_timestamp_ns: Optional[int] = None
    camera_frame_id: Optional[int] = None
    source_index: Optional[int] = None


class VideoSource:
    """Abstract interface for video sources (OpenCV, PySpin, Aravis, etc.).

    Subclasses must implement ``read()``.  Sources that can report hardware
    metadata override ``read_frame()`` and set the class attributes
    ``provides_hw_timestamps`` / ``provides_frame_ids`` to True.
    """

    #: True if ``read_frame`` fills ``hw_timestamp_ns`` (validated at run time).
    provides_hw_timestamps: bool = False
    #: True if ``read_frame`` fills ``camera_frame_id``.
    provides_frame_ids: bool = False

    def __init__(self):
        self._target_fps: Optional[float] = None
        self._target_exposure: Optional[float] = None
        self._target_gain: Optional[float] = None
    
    def open(self) -> bool:
        """Open the video source. Returns True if successful."""
        raise NotImplementedError

    def read(self) -> Tuple[bool, Optional[np.ndarray]]:
        """Read a frame from the source. Returns (success, frame)."""
        raise NotImplementedError

    def read_frame(self) -> FrameInfo:
        """Read a frame with its metadata.

        The default wraps ``read()`` and stamps only the host arrival time, so
        every existing source works unchanged.
        """
        ok, image = self.read()
        return FrameInfo(ok, image, now_ns())

    def release(self) -> None:
        """Release the video source resources."""
        raise NotImplementedError

    @property
    def fps(self) -> float:
        """Get the frame rate of the video source."""
        raise NotImplementedError

    @property
    def frame_width(self) -> int:
        """Get the width of the frames."""
        raise NotImplementedError

    @property
    def frame_height(self) -> int:
        """Get the height of the frames."""
        raise NotImplementedError

    @property
    def exposure(self) -> float:
        """Get the current exposure time (typically in microseconds)."""
        raise NotImplementedError

    @property
    def gain(self) -> float:
        """Get the current gain (typically in dB)."""
        raise NotImplementedError

    def set_fps(self, fps: float) -> bool:
        """Set the frame rate of the video source. Returns True if successful."""
        raise NotImplementedError

    def set_exposure(self, exposure: float) -> bool:
        """Set the exposure time (typically in microseconds). Returns True if successful."""
        raise NotImplementedError

    def set_gain(self, gain: float) -> bool:
        """Set the gain (typically in dB). Returns True if successful."""
        raise NotImplementedError

    def set_position(self, frame_index: int) -> bool:
        """Set the playback position (primarily for video files)."""
        return False


class CV2VideoSource(VideoSource):
    """OpenCV-based video source implementation."""
    
    def __init__(self, camera_index_or_path: Union[int, str] = 0):
        super().__init__()
        self.target = camera_index_or_path
        self.cap: Optional[cv2.VideoCapture] = None

    def open(self) -> bool:
        if self.cap is None:
            self.cap = cv2.VideoCapture(self.target)
            if self.cap.isOpened():
                if self._target_fps is not None:
                    self.cap.set(cv2.CAP_PROP_FPS, self._target_fps)
                if self._target_exposure is not None:
                    self.cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)  # 1 = manual mode
                    self.cap.set(cv2.CAP_PROP_EXPOSURE, self._target_exposure)
                if self._target_gain is not None:
                    self.cap.set(cv2.CAP_PROP_GAIN, self._target_gain)
        return self.cap.isOpened()

    def read(self) -> Tuple[bool, Optional[np.ndarray]]:
        if self.cap is None:
            return False, None
        return self.cap.read()

    def read_frame(self) -> FrameInfo:
        """Read a frame; for video files also report its index in the file.

        No hardware timestamp is reported: ``CAP_PROP_POS_MSEC`` on live
        cameras depends on the backend and is not reliable.
        """
        index = None
        if self.cap is not None and isinstance(self.target, str):
            index = int(self.cap.get(cv2.CAP_PROP_POS_FRAMES))
        ok, image = self.read()
        return FrameInfo(ok, image, now_ns(), source_index=index if ok else None)

    def release(self) -> None:
        if self.cap is not None:
            self.cap.release()
            self.cap = None

    @property
    def fps(self) -> float:
        if self.cap is None:
            self.open()
        if self.cap is None:
            return 0.0
        fps = self.cap.get(cv2.CAP_PROP_FPS)
        return fps if fps > 0.0 else 30.0

    @property
    def frame_width(self) -> int:
        if self.cap is None:
            self.open()
        if self.cap is None:
            return 0
        return int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH))

    @property
    def frame_height(self) -> int:
        if self.cap is None:
            self.open()
        if self.cap is None:
            return 0
        return int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT))

    @property
    def exposure(self) -> float:
        if self.cap is None:
            self.open()
        if self.cap is None:
            return 0.0
        return self.cap.get(cv2.CAP_PROP_EXPOSURE)

    @property
    def gain(self) -> float:
        if self.cap is None:
            self.open()
        if self.cap is None:
            return 0.0
        return self.cap.get(cv2.CAP_PROP_GAIN)

    def set_fps(self, fps: float) -> bool:
        self._target_fps = fps
        if self.cap is None:
            return False
        return self.cap.set(cv2.CAP_PROP_FPS, fps)

    def set_exposure(self, exposure: float) -> bool:
        self._target_exposure = exposure
        if self.cap is None:
            return False
        self.cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)  # 1 = manual mode
        return self.cap.set(cv2.CAP_PROP_EXPOSURE, exposure)

    def set_gain(self, gain: float) -> bool:
        self._target_gain = gain
        if self.cap is None:
            return False
        return self.cap.set(cv2.CAP_PROP_GAIN, gain)

    def set_position(self, frame_index: int) -> bool:
        if self.cap is None:
            return False
        return self.cap.set(cv2.CAP_PROP_POS_FRAMES, frame_index)


class ReplaySource(CV2VideoSource):
    """
    A recorded video plus its sidecar ``<video>.frames.csv`` (written by RecordWorker).

    Replaying through ``FileCaptureWorker`` gives every frame its original
    ``frame_id`` and ``t_capture_ns`` (``t_capture_source = SIDECAR``), so a
    replay's frame log lines up with the live session's.  Without a sidecar
    it behaves like a plain video file (``FILE`` clock).
    """

    def __init__(self, video_path: str, sidecar_path: Optional[str] = None):
        super().__init__(video_path)
        import os
        if sidecar_path is None:
            root, _ = os.path.splitext(video_path)
            candidate = root + '.frames.csv'
            sidecar_path = candidate if os.path.exists(candidate) else None
        self.sidecar_path = sidecar_path
        self.sidecar = self._load(sidecar_path) if sidecar_path else None

    @staticmethod
    def _load(path):
        import csv
        cols = {}
        with open(path, newline='') as f:
            for row in csv.DictReader(f):
                for k, v in row.items():
                    cols.setdefault(k, []).append(v)

        def ints(name):
            return np.array([int(v) if v not in ('', None) else -1 for v in cols.get(name, [])],
                            dtype=np.int64)
        return {
            'frame_id': ints('frame_id'),
            'camera_frame_id': ints('camera_frame_id'),
            't_capture_ns': ints('t_capture_ns'),
            'hw_timestamp_ns': ints('hw_timestamp_ns'),
            'wall_time': np.array([float(v) if v else np.nan for v in cols.get('wall_time', [])]),
        }

    def sidecar_row(self, index: int) -> Optional[dict]:
        """The sidecar entry of the *index*-th frame of the video, or None."""
        if self.sidecar is None or index is None or not (0 <= index < len(self.sidecar['frame_id'])):
            return None
        s = self.sidecar

        def opt(v):
            return None if v < 0 else int(v)
        return {
            'frame_id': int(s['frame_id'][index]),
            't_capture_ns': int(s['t_capture_ns'][index]),
            'camera_frame_id': opt(s['camera_frame_id'][index]),
            'hw_timestamp_ns': opt(s['hw_timestamp_ns'][index]),
            'wall_time': float(s['wall_time'][index]),
        }
