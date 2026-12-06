"""
Open a VideoSource from a short spec string, for the devel scripts.

    cv2:0            OpenCV camera index 0
    file:/path.mp4   video file (OpenCV)
    aravis:0         AravisVideoSource from ptparadigms/custom_videosources.py
    pyspin:0         PySpinVideoSource from ptparadigms/custom_videosources.py

The ptparadigms directory is found next to this repository, or at
$PTPARADIGMS_PATH.
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from phonotaxis.videosource import CV2VideoSource  # noqa: E402


def _ptparadigms_path():
    return os.environ.get('PTPARADIGMS_PATH',
                          os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'ptparadigms')))


def open_source(spec: str):
    kind, _, arg = spec.partition(':')
    if kind == 'cv2':
        return CV2VideoSource(int(arg or 0))
    if kind == 'file':
        return CV2VideoSource(arg)
    if kind in ('aravis', 'pyspin'):
        sys.path.insert(0, _ptparadigms_path())
        import custom_videosources as cvs
        cls = cvs.AravisVideoSource if kind == 'aravis' else cvs.PySpinVideoSource
        return cls(int(arg or 0))
    raise ValueError(f"Unknown source spec '{spec}' (use cv2:N, file:PATH, aravis:N or pyspin:N)")
