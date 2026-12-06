"""
Framework modules for the main chain (see ``pipeline.py``).

These are task-agnostic and have a known, measured cost, so they run inline
in the main chain.  Paradigms configure them; they do not subclass them.
"""

from typing import Optional

from .pipeline import FramePacket, Module
from .resultbus import WorkerResult
from .videoworkers import ContourTracker


class Tracker(Module):
    """
    Dark-object tracker: wraps ``ContourTracker`` as an inline module.

    Output: the ``ContourTracker`` dict (``frame`` for display, ``points``,
    ``contour``, ``orientations``, ``area``) plus ``crop_center`` (the
    centroid, or None when nothing is tracked).

    Parameters (``update``): ``threshold``, ``minarea``, ``mode``
    ('grayscale'/'binary'), ``tracking``, and ``mask``: ``('circular',
    [cx, cy, r])``, ``('rectangular', [x1, y1, x2, y2])`` or None.
    """

    def __init__(self, tracker: Optional[ContourTracker] = None, name: str = 'contour_tracker'):
        self.name = name
        self.tracker = tracker if tracker is not None else ContourTracker(128, 4000)

    def step(self, packet: FramePacket) -> dict:
        f = packet.frame
        msg = WorkerResult(f.wall_time, {'frame': f.image}, 'capture', frame_id=f.frame_id)
        out = self.tracker(msg)
        pts = out.get('points') or ()
        c = pts[0] if pts else (-1, -1)
        out['crop_center'] = c if c[0] >= 0 else None
        return out

    def update(self, **params):
        t = self.tracker
        for k, v in params.items():
            if k == 'mask':
                if v is None:
                    t.disable_mask()
                else:
                    kind, coords = v
                    (t.set_circular_mask if kind == 'circular' else t.set_rectangular_mask)(coords)
            elif k in ('threshold', 'minarea', 'mode', 'tracking', 'blur_sigma'):
                setattr(t, k, v)
            else:
                raise ValueError(f"Tracker has no parameter '{k}'")

    def log_fields(self, out):
        pts = out.get('points') or ()
        x, y = pts[0] if pts else (-1, -1)
        o = out.get('orientations') or (0.0,)
        return {'x': int(x), 'y': int(y), 'area': float(out.get('area', 0.0)),
                'orientation': float(o[0])}
