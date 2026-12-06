"""
Built-in detectors and the control mapper: ``Observation`` -> events / control values.

All of them are configured, not subclassed, and work in two ways:

* inline in the main chain (``chain.add(detector)``): ``step(packet)`` reads
  the ``Observation`` of the ``source`` module (default ``'kinematics'``),
  and the events are added to ``packet.events``;
* inside task logic: call ``process(obs)`` directly.

Edges are computed in capture time (``obs.t_capture_ns``), never wall-clock
time, so a replay of the same frames gives the same events.

Edge logic shared by the detectors (``EdgeDetector``):

* ``{name}in`` when the condition becomes true, ``{name}out`` when it
  becomes false;
* ``min_dwell_s``: the new level must hold continuously for this long
  (capture time) before the edge is emitted.  The event is stamped with the
  frame that completes the dwell, and ``t_onset_ns`` is the capture time of
  the frame where the level changed.  0 (default) emits on the first frame,
  so a visit that lasts one frame gives an ``in`` and an ``out``;
* ``rearm()``: forget the current level (it becomes "outside") so that the
  next frame inside emits ``in`` again (used when a state machine starts).
"""

import math
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from .latest import LatestValue
from .pipeline import Event, FramePacket, Module, Observation


class EdgeDetector:
    """Level -> debounced edges, in capture time."""

    def __init__(self, name: str, min_dwell_s: float = 0.0, min_dwell_out_s: Optional[float] = None,
                 source: str = ''):
        self.name = name
        self.source = source or name
        self.min_dwell_in_ns = int(min_dwell_s * 1e9)
        self.min_dwell_out_ns = int((min_dwell_s if min_dwell_out_s is None else min_dwell_out_s) * 1e9)
        self.level = False                 # debounced level
        self._pending: Optional[bool] = None
        self._pending_since: Optional[int] = None

    def rearm(self):
        self.level = False
        self._pending = None
        self._pending_since = None

    def update(self, raw: bool, frame_id: int, t_ns: int) -> Optional[Event]:
        if raw == self.level:
            self._pending = None
            return None
        if self._pending is not raw:
            self._pending = raw
            self._pending_since = t_ns
        dwell = self.min_dwell_in_ns if raw else self.min_dwell_out_ns
        if t_ns - self._pending_since >= dwell:
            self.level = raw
            onset = self._pending_since
            self._pending = None
            return Event(f"{self.name}{'in' if raw else 'out'}", frame_id, t_ns, self.source, onset)
        return None


def _observation(packet: FramePacket, source: str) -> Optional[Observation]:
    obs = packet.get(source)
    if obs is None or isinstance(obs, Observation):
        return obs
    # A tracker dict: build a minimal observation (positions only).
    pts = obs.get('points') or ()
    x, y = pts[0] if pts else (-1, -1)
    f = packet.frame
    return Observation(f.frame_id, f.t_capture_ns, f.t_capture_source, float(x), float(y),
                       valid=bool(x >= 0 and y >= 0))


class Detector(Module):
    """Base class of the inline detectors: ``process(obs) -> [Event]``."""

    source = 'kinematics'

    def process(self, obs: Observation) -> List[Event]:
        raise NotImplementedError

    def declare_events(self) -> List[str]:
        raise NotImplementedError

    def step(self, packet: FramePacket) -> List[Event]:
        obs = _observation(packet, self.source)
        if obs is None:
            return []
        events = self.process(obs)
        if events:
            packet.events.extend(events)
        return events


def _stamp_clock(events: List[Event], obs: Observation) -> List[Event]:
    for e in events:
        if e.t_capture_source < 0:
            e.t_capture_source = obs.t_capture_source
    return events

    def log_fields(self, events):
        return {}


# ---------------------------------------------------------------------------
# Zones
# ---------------------------------------------------------------------------

def point_in_zone(x: float, y: float, kind: str, coords: Sequence[float]) -> bool:
    """Is (x, y) inside a ``'circular'`` (cx, cy, r) or ``'rectangular'`` (x1, y1, x2, y2) zone?"""
    if x < 0 or y < 0:
        return False
    if kind == 'circular':
        cx, cy, r = coords
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r
    if kind == 'rectangular':
        x1, y1, x2, y2 = coords
        return x1 <= x <= x2 and y1 <= y <= y2
    raise ValueError(f"unknown zone type '{kind}'")


def check_zone(kind: str, coords: Sequence[float]):
    if kind not in ('circular', 'rectangular'):
        raise ValueError(f"Invalid zone type '{kind}'. Must be 'circular' or 'rectangular'")
    n = 3 if kind == 'circular' else 4
    if len(coords) != n:
        raise ValueError(f"{kind.capitalize()} zone requires {n} coordinates, got {len(coords)}")


class ZoneDetector(Detector):
    """
    Zone entries and exits of the tracked centroid: ``{zone}in`` / ``{zone}out``.

    Args:
        zones: ``{name: ('circular', (cx, cy, r)) | ('rectangular', (x1, y1, x2, y2))}``.
        min_dwell_s: minimum time inside (and outside) before an edge is emitted.
        source: module whose ``Observation`` (or tracker dict) is read.

    A frame where nothing is tracked counts as outside every zone.

    Parameters (``update``): ``zones`` (replace all), ``add_zone=(name, kind,
    coords)``, ``remove_zone=name``, ``min_dwell_s``, ``rearm=True``.
    """

    def __init__(self, zones: Optional[Dict[str, Tuple[str, Sequence[float]]]] = None,
                 min_dwell_s: float = 0.0, source: str = 'kinematics', name: str = 'zones'):
        self.name = name
        self.source = source
        self.min_dwell_s = min_dwell_s
        self.zones: Dict[str, Tuple[str, tuple]] = {}
        self._edges: Dict[str, EdgeDetector] = {}
        for zname, (kind, coords) in (zones or {}).items():
            self.add_zone(zname, kind, coords)

    def add_zone(self, name: str, kind: str, coords: Sequence[float]):
        check_zone(kind, coords)
        self.zones[name] = (kind, tuple(coords))
        if name not in self._edges:
            self._edges[name] = EdgeDetector(name, self.min_dwell_s, source=self.name)

    def remove_zone(self, name: str):
        self.zones.pop(name, None)
        self._edges.pop(name, None)

    def declare_events(self) -> List[str]:
        out = []
        for z in self.zones:
            out += [f'{z}in', f'{z}out']
        return out

    def inside(self) -> Dict[str, bool]:
        """Debounced level of each zone."""
        return {z: e.level for z, e in self._edges.items()}

    def update(self, **params):
        for k, v in params.items():
            if k == 'zones':
                for z in list(self.zones):
                    if z not in v:
                        self.remove_zone(z)
                for z, (kind, coords) in v.items():
                    self.add_zone(z, kind, coords)
            elif k == 'add_zone':
                self.add_zone(*v)
            elif k == 'remove_zone':
                self.remove_zone(v)
            elif k == 'min_dwell_s':
                self.min_dwell_s = v
                for e in self._edges.values():
                    e.min_dwell_in_ns = e.min_dwell_out_ns = int(v * 1e9)
            elif k == 'rearm':
                if v:
                    for e in self._edges.values():
                        e.rearm()
            else:
                raise ValueError(f"ZoneDetector has no parameter '{k}'")

    def process(self, obs: Observation) -> List[Event]:
        events = []
        x, y = (obs.x, obs.y) if obs.valid else (-1.0, -1.0)
        for z, (kind, coords) in self.zones.items():
            ev = self._edges[z].update(point_in_zone(x, y, kind, coords), obs.frame_id, obs.t_capture_ns)
            if ev is not None:
                events.append(ev)
        return _stamp_clock(events, obs)

    def log_fields(self, events):
        return {f'{z}.inside': e.level for z, e in self._edges.items()}


# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------

class ThresholdDetector(Detector):
    """
    An edge when ``Observation`` variables enter / leave ranges.

    Args:
        name: event prefix (``{name}in`` / ``{name}out``).
        ranges: ``{variable: (low, high)}``; None for an open side.  The
            condition is that *every* variable is inside its range
            (``low <= v <= high``).  Example: ``{'velocity': (100, None),
            'angular_velocity': (2, 10)}``.
        hysteresis: ``{variable: h}``: once the condition holds, each range is
            widened by *h* on both sides for it to keep holding.
        min_dwell_s: see the module doc.
        require_valid: the condition is false on frames where nothing is tracked.

    ``active`` is the debounced level, ``raw`` the undebounced condition of the
    last frame.  Parameters (``update``): ``ranges``, ``hysteresis``,
    ``min_dwell_s``, ``rearm=True``.
    """

    def __init__(self, name: str, ranges: Dict[str, Tuple[Optional[float], Optional[float]]],
                 hysteresis: Optional[Dict[str, float]] = None, min_dwell_s: float = 0.0,
                 require_valid: bool = True, source: str = 'kinematics'):
        self.name = name
        self.source = source
        self.ranges = dict(ranges)
        self.hysteresis = dict(hysteresis or {})
        self.require_valid = require_valid
        self.edge = EdgeDetector(name, min_dwell_s, source=name)
        self.raw = False

    @property
    def active(self) -> bool:
        return self.edge.level

    def declare_events(self) -> List[str]:
        return [f'{self.name}in', f'{self.name}out']

    def update(self, **params):
        for k, v in params.items():
            if k == 'ranges':
                self.ranges = dict(v)
            elif k == 'hysteresis':
                self.hysteresis = dict(v)
            elif k == 'min_dwell_s':
                self.edge.min_dwell_in_ns = self.edge.min_dwell_out_ns = int(v * 1e9)
            elif k == 'rearm':
                if v:
                    self.edge.rearm()
            else:
                raise ValueError(f"ThresholdDetector has no parameter '{k}'")

    def condition(self, obs: Observation) -> bool:
        if self.require_valid and not obs.valid:
            return False
        widen = self.raw   # hysteresis relative to the last raw condition
        for var, (lo, hi) in self.ranges.items():
            v = getattr(obs, var)
            h = self.hysteresis.get(var, 0.0) if widen else 0.0
            if lo is not None and v < lo - h:
                return False
            if hi is not None and v > hi + h:
                return False
        return True

    def process(self, obs: Observation) -> List[Event]:
        self.raw = self.condition(obs)
        ev = self.edge.update(self.raw, obs.frame_id, obs.t_capture_ns)
        return _stamp_clock([ev], obs) if ev is not None else []

    def log_fields(self, events):
        return {'active': self.active}


# ---------------------------------------------------------------------------
# Control mapping
# ---------------------------------------------------------------------------

def wrap_angle(a: float) -> float:
    """Wrap to [-π, π)."""
    return (a + math.pi) % (2.0 * math.pi) - math.pi


class ControlMapper(Module):
    """
    Map one variable of the ``Observation`` to a control parameter.

    Args:
        param: name of the output parameter (e.g. ``'azimuth'``, ``'gain'``).
        variable: an ``Observation`` attribute (``'x'``, ``'velocity'``, ...)
            or, when a target point is set, ``'target_distance'`` (px) or
            ``'target_bearing'`` (angle of the target relative to the heading,
            radians in [-π, π), positive = counter-clockwise in image
            coordinates).
        mapping: ``'linear'`` (``in_range`` -> ``out_range``) or ``'table'``
            (piecewise-linear through ``table = [(in, out), ...]``).
        clip: clip the output to ``out_range`` (linear) / the table ends.
        target: ``(x, y)`` target point (also settable with ``update(target=...)``).
        output: the ``LatestValue`` written (one is created if omitted).
            Branch 4 connects it to the sound engine's steering.

    Output (also the module's step output): ``{param: value}``, written with
    the frame's ``frame_id`` and capture time.  Nothing is written on frames
    where nothing is tracked (or no target is set when one is needed), so a
    reader sees the value age and can fade.
    """

    def __init__(self, param: str, variable: str, mapping: str = 'linear',
                 in_range: Tuple[float, float] = (0.0, 1.0), out_range: Tuple[float, float] = (0.0, 1.0),
                 table: Optional[Iterable[Tuple[float, float]]] = None, clip: bool = True,
                 target: Optional[Tuple[float, float]] = None, output: Optional[LatestValue] = None,
                 source: str = 'kinematics', name: Optional[str] = None):
        if mapping not in ('linear', 'table'):
            raise ValueError("mapping must be 'linear' or 'table'")
        if mapping == 'table' and not table:
            raise ValueError("mapping='table' needs a table")
        self.name = name or f'control.{param}'
        self.param = param
        self.variable = variable
        self.mapping = mapping
        self.in_range = tuple(in_range)
        self.out_range = tuple(out_range)
        self.clip = clip
        self.table = None
        if table is not None:
            t = np.asarray(sorted(table), dtype=np.float64)
            self.table = (t[:, 0], t[:, 1])
        self.target = tuple(target) if target is not None else None
        self.source = source
        self.output = output if output is not None else LatestValue()

    def update(self, **params):
        for k, v in params.items():
            if k == 'target':
                self.target = tuple(v) if v is not None else None
            elif k == 'table':
                t = np.asarray(sorted(v), dtype=np.float64)
                self.table = (t[:, 0], t[:, 1])
            elif k in ('in_range', 'out_range'):
                setattr(self, k, tuple(v))
            elif k in ('clip', 'variable'):
                setattr(self, k, v)
            else:
                raise ValueError(f"ControlMapper has no parameter '{k}'")

    def value_of(self, obs: Observation) -> Optional[float]:
        if not obs.valid:
            return None
        if self.variable in ('target_distance', 'target_bearing'):
            if self.target is None:
                return None
            dx, dy = self.target[0] - obs.x, self.target[1] - obs.y
            if self.variable == 'target_distance':
                return math.hypot(dx, dy)
            return wrap_angle(math.atan2(dy, dx) - obs.heading)
        return float(getattr(obs, self.variable))

    def map(self, v: float) -> float:
        if self.mapping == 'table':
            xs, ys = self.table
            if not self.clip and (v < xs[0] or v > xs[-1]):
                i = 0 if v < xs[0] else -2
                slope = (ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i]) if xs[i + 1] != xs[i] else 0.0
                return float(ys[i] + slope * (v - xs[i]))
            return float(np.interp(v, xs, ys))
        (a, b), (c, d) = self.in_range, self.out_range
        u = (v - a) / (b - a) if b != a else 0.0
        out = c + u * (d - c)
        if self.clip:
            out = min(max(out, min(c, d)), max(c, d))
        return out

    def process(self, obs: Observation) -> Optional[Dict[str, float]]:
        v = self.value_of(obs)
        if v is None:
            return None
        out = {self.param: self.map(v)}
        self.output.write(out, obs.frame_id, obs.t_capture_ns)
        return out

    def step(self, packet: FramePacket):
        obs = _observation(packet, self.source)
        return None if obs is None else self.process(obs)

    def log_fields(self, out):
        return {} if not out else {self.param: out[self.param]}
