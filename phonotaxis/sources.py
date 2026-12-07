"""
Open a ``VideoSource`` from a short spec string, so a script can switch
between the rig camera, a webcam, a file and a simulated camera without
code changes (``--source`` in the examples and devel scripts).

    mouse                 SimulatedCamera following the mouse (see simsources.py)
    synthetic[:MOTION]    SimulatedCamera on a path: figure8 (default), circle, still
    synthetic-host        SimulatedCamera without hardware timestamps (webcam-like)
    cv2:N  (or just N)    OpenCV camera index N (webcams; host clock)
    file:PATH  (or PATH)  video file, played at its frame rate (FILE clock)
    replay:PATH           recording + sidecar, every frame with its original
                          frame_id and capture time (use VideoThread(replay=True))
    aravis:N              AravisVideoSource (FLIR via Aravis) from ptparadigms
    pyspin:N              PySpinVideoSource (FLIR via Spinnaker) from ptparadigms

The ptparadigms directory is found at ``$PTPARADIGMS_PATH``,
``config.PTPARADIGMS_PATH``, or next to this repository.

``default_source_spec()`` is ``config.VIDEO_SOURCE`` if set, otherwise
``'mouse'``: on a development PC everything runs on the simulated camera.
"""

import os
import sys
from typing import Optional

from .videosource import CV2VideoSource, ReplaySource, VideoSource


def _config():
    try:
        from phonotaxis import config
        return config
    except ImportError:
        return None


def default_source_spec() -> str:
    return str(getattr(_config(), 'VIDEO_SOURCE', 'mouse'))


def ptparadigms_path() -> str:
    env = os.environ.get('PTPARADIGMS_PATH')
    if env:
        return env
    cfg = getattr(_config(), 'PTPARADIGMS_PATH', None)
    if cfg:
        return cfg
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.abspath(os.path.join(repo, '..', 'ptparadigms'))


def is_replay(spec: str) -> bool:
    return str(spec).startswith('replay:')


def open_source(spec, fps: Optional[float] = None) -> VideoSource:
    """
    The ``VideoSource`` for *spec* (see module doc).  *fps* sets the rate of a
    simulated camera, and is requested from a real camera (if it supports it)
    when the source is opened.
    """
    if isinstance(spec, VideoSource):
        return spec
    spec = str(spec)
    kind, _, arg = spec.partition(':')
    if kind in ('mouse', 'synthetic', 'synthetic-host'):
        from .simsources import SimulatedCamera
        motion = 'mouse' if kind == 'mouse' else (arg or 'figure8')
        return SimulatedCamera(fps=fps or 210.0, motion=motion,
                               clock='host' if kind == 'synthetic-host' else 'camera')
    if kind == 'cv2' or spec.isdigit():
        src = CV2VideoSource(int(arg or 0) if kind == 'cv2' else int(spec))
    elif kind == 'file':
        src = CV2VideoSource(arg)
    elif kind == 'replay':
        return ReplaySource(arg)
    elif kind in ('aravis', 'pyspin'):
        path = ptparadigms_path()
        if path not in sys.path:
            sys.path.insert(0, path)
        try:
            import custom_videosources as cvs
        except ImportError as e:
            raise ImportError(f"'{spec}' needs ptparadigms/custom_videosources.py (looked in {path}; "
                              f"set PTPARADIGMS_PATH): {e}") from e
        cls = cvs.AravisVideoSource if kind == 'aravis' else cvs.PySpinVideoSource
        src = cls(int(arg or 0))
    elif os.path.exists(spec):
        src = CV2VideoSource(spec)
    else:
        raise ValueError(f"Unknown video source '{spec}' (use mouse, synthetic[:figure8|circle|still], "
                         f"synthetic-host, cv2:N, file:PATH, replay:PATH, aravis:N or pyspin:N)")
    if fps:
        src._target_fps = fps
    return src
