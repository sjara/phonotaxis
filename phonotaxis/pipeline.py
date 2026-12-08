"""
Modules, connections and the main chain of the video pipeline (Qt-free).

Model
-----
The pipeline is built from **modules** joined by **connections**:

* A module is only a computation, ``step(input) -> output``.  It does not know
  which thread it runs on.
* The connection decides the thread and the timing alignment:

  ========================  ==========================  =====================================
  Connection                Thread                      Alignment
  ========================  ==========================  =====================================
  inline (``chain.add``)    the main chain's            same frame; adds its time to the chain
  fork-join                 (not implemented yet)       same frame; waits for all branches
  ``AsyncLatest``           its own                     newest input only; output read as a
                                                        latest value with its frame and age
  ``AsyncLossless``         its own                     every input, in order, in batches;
                                                        lag and backlog are reported
  ========================  ==========================  =====================================

* ``MainChain`` is the one clocked chain per camera.  It takes the newest
  captured frame (skipped frames are counted), runs its inline modules in
  order on a ``FramePacket``, stamps each step's time, checks the time budget,
  hands the packet to its sinks and publishes it on ``chain.output``.  Async
  modules come back into the chain only through ``packet.read_latest(name)``,
  which never waits (except in replay, see below) and records the source
  frame and age of the value it returns.
* ``FrameLog`` stores one compact row per processed frame (ids, clocks, step
  times, module scalars, merge alignment, errors) in a writer thread.

Rules for code that runs on a pipeline thread: NumPy or ``@njit(nogil=True)``
for per-frame math, no blocking I/O, no GUI calls.  The framework measures
instead of trusting: step times, budget, lag and backlog all go to the log.
"""

import collections
import math
import sys
import threading
import time
import warnings
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

import numpy as np

from .latest import Latest, LatestValue
from .timing import now_ns, probes

#: Switch interval set when a pipeline starts (Python's default is 5 ms).
SWITCH_INTERVAL_S = 0.0005


def set_switch_interval() -> None:
    """Make the interpreter switch threads every 0.5 ms (default 5 ms)."""
    if sys.getswitchinterval() > SWITCH_INTERVAL_S:
        sys.setswitchinterval(SWITCH_INTERVAL_S)


# ---------------------------------------------------------------------------
# Data passed between modules
# ---------------------------------------------------------------------------

@dataclass
class Frame:
    """One captured frame with its identity and clocks (see ``timing.py``)."""
    frame_id: int
    image: np.ndarray
    t_capture_ns: int
    t_capture_source: int
    t_arrival_ns: int
    wall_time: float
    camera_frame_id: Optional[int] = None
    hw_timestamp_ns: Optional[int] = None

    @classmethod
    def from_result(cls, msg) -> 'Frame':
        """Build from a capture ``WorkerResult``."""
        m = msg.meta or {}
        t_arr = m.get('t_arrival_ns')
        if t_arr is None:
            t_arr = now_ns()
        return cls(
            frame_id=-1 if msg.frame_id is None else msg.frame_id,
            image=msg.data.get('frame'),
            t_capture_ns=m.get('t_capture_ns', t_arr),
            t_capture_source=m.get('t_capture_source', -1),
            t_arrival_ns=t_arr,
            wall_time=msg.timestamp,
            camera_frame_id=m.get('camera_frame_id'),
            hw_timestamp_ns=m.get('hw_timestamp_ns'),
        )


@dataclass
class FramePacket:
    """Everything the main chain computed for one frame."""
    frame: Frame
    results: Dict[str, Any] = field(default_factory=dict)       # module name -> output
    timings: Dict[str, tuple] = field(default_factory=dict)     # module name -> (start_ns, end_ns)
    merges: Dict[str, tuple] = field(default_factory=dict)      # source -> (source frame_id, age_ns)
    events: List[Any] = field(default_factory=list)             # events emitted on this frame
    error: Optional[str] = None
    chain: Any = None                                           # the MainChain (for read_latest)

    @property
    def frame_id(self) -> int:
        return self.frame.frame_id

    @property
    def t_capture_ns(self) -> int:
        return self.frame.t_capture_ns

    def get(self, name: str, default=None):
        return self.results.get(name, default)

    def read_latest(self, name: str) -> Optional[Latest]:
        """Newest output of the async-latest connection *name*; the alignment is logged."""
        return self.chain.read_latest(name, self)


@dataclass
class Tagged:
    """An async module's output, tagged with the frame it came from."""
    frame_id: int
    t_capture_ns: int
    value: Any
    source: str = ''


@dataclass
class Observation:
    """
    What perception knows about the animal on one frame (task-agnostic).

    Positions are pixels, angles radians, velocities px/s and rad/s, computed
    from the frames' capture times (see ``kinematics.Kinematics``).  When
    nothing was tracked ``valid`` is False, ``x``/``y`` are -1 and the
    velocities are 0.
    """
    frame_id: int
    t_capture_ns: int
    t_capture_source: int = -1
    x: float = -1.0
    y: float = -1.0
    orientation: float = 0.0
    area: float = 0.0
    velocity: float = 0.0
    heading: float = 0.0
    angular_velocity: float = 0.0
    dt: float = math.nan          # s since the previous tracked sample (NaN: none)
    valid: bool = False
    wall_time: float = math.nan   # time.time() when the frame was captured (for joining with older data)

    @property
    def t_capture_s(self) -> float:
        return self.t_capture_ns * 1e-9


@dataclass
class Event:
    """
    A discrete event for the state machine (``{input}in`` / ``{input}out``).

    It carries the frame it was detected on.  With a minimum dwell time the
    event is emitted on the frame that completes the dwell; ``t_onset_ns`` is
    the capture time of the frame where the condition started.
    """
    name: str
    frame_id: int
    t_capture_ns: int
    source: str = ''
    t_onset_ns: Optional[int] = None
    t_capture_source: int = -1     # CaptureClock code of t_capture_ns (-1 unknown)


@dataclass
class TaskOutput:
    """Output of task logic for one observation: events, control values, task variables."""
    frame_id: int
    t_capture_ns: int
    events: List[Event] = field(default_factory=list)
    control: Dict[str, float] = field(default_factory=dict)
    vars: Dict[str, Any] = field(default_factory=dict)


def _frame_of(item):
    """(frame_id, t_capture_ns) of an item: attributes, or keys of a dict."""
    if isinstance(item, dict):
        return item.get('frame_id'), item.get('t_capture_ns')
    return getattr(item, 'frame_id', None), getattr(item, 't_capture_ns', None)


# ---------------------------------------------------------------------------
# Modules
# ---------------------------------------------------------------------------

class Module:
    """
    Base class for pipeline modules.  Only ``step`` is required.

    * ``step(x)``: one input -> one output (None means "no output").  For inline
      modules ``x`` is the ``FramePacket``; read earlier modules' outputs with
      ``x.get(name)``.
    * ``step_batch(xs)``: used by ``AsyncLossless``; defaults to ``step`` per item.
    * ``update(**params)``: parameter change, applied between frames/batches.
    * ``log_fields(output)``: scalars to store in the frame log.
    """

    name: str = 'module'

    def step(self, x):
        raise NotImplementedError

    def step_batch(self, xs: Sequence) -> List:
        out = []
        for x in xs:
            y = self.step(x)
            if y is not None:
                out.append(y)
        return out

    def update(self, **params) -> None:
        for k, v in params.items():
            setattr(self, k, v)

    def log_fields(self, output) -> Dict[str, float]:
        return {}

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class FunctionModule(Module):
    """Wrap a plain function ``f(x) -> output`` as a module."""

    def __init__(self, name: str, fn: Callable, log_fields: Optional[Callable] = None):
        self.name = name
        self.fn = fn
        self._log_fields = log_fields

    def step(self, x):
        return self.fn(x)

    def log_fields(self, output):
        return self._log_fields(output) if self._log_fields else {}


# ---------------------------------------------------------------------------
# Topics and subscriptions
# ---------------------------------------------------------------------------

class LatestSubscription:
    """Keeps only the newest item; items replaced before being taken are counted."""

    def __init__(self):
        self._item = None
        self._fresh = False
        self._cond = threading.Condition()
        self.skipped = 0

    def put(self, item) -> None:
        with self._cond:
            if self._fresh:
                self.skipped += 1
            self._item = item
            self._fresh = True
            self._cond.notify()

    def take(self, timeout: Optional[float] = None):
        with self._cond:
            if not self._fresh:
                self._cond.wait(timeout)
            if not self._fresh:
                return None
            self._fresh = False
            item, self._item = self._item, None
            return item

    def pending(self) -> int:
        return int(self._fresh)


class LosslessSubscription:
    """
    Unbounded-in-practice FIFO: every item is kept, in order.

    It has a (large) capacity so a stuck consumer cannot exhaust memory.
    Reaching it is an error: the item is dropped, counted in ``overflow``
    and warned about, never silently.
    """

    def __init__(self, capacity: int = 100_000, name: str = ''):
        self.capacity = capacity
        self.name = name
        self._q = collections.deque()
        self._cond = threading.Condition()
        self.overflow = 0

    def put(self, item) -> None:
        with self._cond:
            if len(self._q) >= self.capacity:
                self.overflow += 1
                if self.overflow == 1:
                    warnings.warn(f"[{self.name}] lossless queue full ({self.capacity}); "
                                  f"dropping items. The consumer is not keeping up.",
                                  RuntimeWarning, stacklevel=2)
                return
            self._q.append(item)
            self._cond.notify()

    def take_all(self, timeout: Optional[float] = None) -> list:
        with self._cond:
            if not self._q:
                self._cond.wait(timeout)
            items = list(self._q)
            self._q.clear()
            return items

    def pending(self) -> int:
        return len(self._q)


class Topic:
    """Fan-out of items to subscriptions (latest-only or lossless)."""

    def __init__(self, name: str):
        self.name = name
        self._subs: list = []
        self._lock = threading.Lock()

    def subscribe_latest(self) -> LatestSubscription:
        s = LatestSubscription()
        with self._lock:
            self._subs.append(s)
        return s

    def subscribe_lossless(self, capacity: int = 100_000) -> LosslessSubscription:
        s = LosslessSubscription(capacity, name=self.name)
        with self._lock:
            self._subs.append(s)
        return s

    def subscribe_callback(self, fn: Callable[[Any], None]) -> Callable:
        """Call *fn(item)* on the publisher's thread for every item (must be fast)."""
        s = _CallbackSubscription(fn, self.name)
        with self._lock:
            self._subs.append(s)
        return fn

    def publish(self, item) -> None:
        for s in self._subs:      # list replaced only under lock; iteration is safe
            s.put(item)


class _CallbackSubscription:
    def __init__(self, fn, name):
        self.fn = fn
        self.name = name
        self.errors = 0

    def put(self, item) -> None:
        try:
            self.fn(item)
        except Exception as e:   # a broken listener must not stop the publisher
            self.errors += 1
            if self.errors == 1:
                warnings.warn(f"[{self.name}] callback failed: {type(e).__name__}: {e}",
                              RuntimeWarning, stacklevel=2)


class EventSink:
    """
    Collects the events of one camera's pipeline (detectors and task logic).

    ``emit`` records every event in ``log`` (with the time it was emitted)
    and passes it to the listeners on the caller's thread.  In this version
    the ``VideoThread`` listener forwards events to the GUI thread with a
    queued Qt signal.
    """

    def __init__(self):
        self.log: List[tuple] = []     # (Event, t_emit_ns)
        self._listeners: List[Callable[[Event], None]] = []
        self._lock = threading.Lock()
        self.listener_errors = 0

    def add_listener(self, fn: Callable[[Event], None]) -> None:
        with self._lock:
            self._listeners = self._listeners + [fn]

    def remove_listener(self, fn: Callable[[Event], None]) -> None:
        with self._lock:
            self._listeners = [f for f in self._listeners if f is not fn]

    def emit(self, events: Sequence[Event]) -> None:
        if not events:
            return
        t = now_ns()
        with self._lock:
            self.log.extend((e, t) for e in events)
            listeners = self._listeners
        for e in events:
            probes.stamp(f'event.{e.name}', e.frame_id, t)
            for fn in listeners:
                try:
                    fn(e)
                except Exception as ex:
                    self.listener_errors += 1
                    if self.listener_errors == 1:
                        warnings.warn(f"event listener failed: {type(ex).__name__}: {ex}",
                                      RuntimeWarning, stacklevel=2)

    def events(self) -> List[Event]:
        with self._lock:
            return [e for e, _ in self.log]

    def save(self, h5group) -> None:
        """Write the event log as columns (name, frame_id, t_capture_ns, t_onset_ns, source, t_emit_ns)."""
        import h5py
        with self._lock:
            log = list(self.log)
        sd = h5py.string_dtype()
        h5group.create_dataset('name', data=np.array([e.name for e, _ in log], dtype=object), dtype=sd)
        h5group.create_dataset('source', data=np.array([e.source for e, _ in log], dtype=object), dtype=sd)
        h5group.create_dataset('frame_id', data=np.array([e.frame_id for e, _ in log], dtype=np.int64))
        h5group.create_dataset('t_capture_ns', data=np.array([e.t_capture_ns for e, _ in log], dtype=np.int64))
        h5group.create_dataset('t_onset_ns', data=np.array(
            [-1 if e.t_onset_ns is None else e.t_onset_ns for e, _ in log], dtype=np.int64))
        h5group.create_dataset('t_emit_ns', data=np.array([t for _, t in log], dtype=np.int64))
        h5group.create_dataset('t_capture_source', data=np.array(
            [e.t_capture_source for e, _ in log], dtype=np.int8))


# ---------------------------------------------------------------------------
# Async connections
# ---------------------------------------------------------------------------

class _AsyncBase:
    def __init__(self, module: Module, name: Optional[str]):
        self.module = module
        self.name = name or module.name
        self.output = Topic(self.name)
        self.value = LatestValue()
        self.running = False
        self.processed = 0
        self.errors = 0
        self.last_error: Optional[str] = None
        self.last_lag_ns = 0
        self.max_lag_ns = 0
        self.last_step_ns = 0
        self._updates = collections.deque()
        self._thread: Optional[threading.Thread] = None
        self._busy = False

    def update(self, **params) -> None:
        """Change module parameters; applied before the next step/batch."""
        self._updates.append(params)

    def _apply_updates(self):
        while self._updates:
            self.module.update(**self._updates.popleft())

    def _emit(self, out, src_item):
        """Publish one output.  Outputs without a frame_id attribute are wrapped in
        ``Tagged`` (frame from a ``frame_id`` key if present, else from *src_item*)."""
        fid, tcap = _frame_of(out)
        if fid is None:
            fid, tcap = _frame_of(src_item)
        elif tcap is None:
            tcap = _frame_of(src_item)[1] if _frame_of(src_item)[0] == fid else None
        if not hasattr(out, 'frame_id'):
            out = Tagged(fid if fid is not None else -1, tcap if tcap is not None else 0,
                         out, self.name)
        self.value.write(out, fid, tcap)
        self.output.publish(out)
        if tcap:
            lag = now_ns() - tcap
            self.last_lag_ns = lag
            if lag > self.max_lag_ns:
                self.max_lag_ns = lag

    def start(self) -> None:
        if self._thread is not None:
            return
        self.running = True
        self.module.start()
        self._thread = threading.Thread(target=self._run, name=self.name, daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self.running = False
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
        self.module.stop()

    @property
    def idle(self) -> bool:
        return not self._busy and self.pending == 0

    def _record_error(self, e):
        self.errors += 1
        self.last_error = f"{type(e).__name__}: {e}"
        if self.errors == 1:
            warnings.warn(f"[{self.name}] {self.last_error}", RuntimeWarning, stacklevel=2)


class AsyncLatest(_AsyncBase):
    """
    Run *module* on its own thread on the newest item of *source*.

    Its output is available as ``self.value`` (a ``LatestValue``, read with
    its source frame and age) and published on ``self.output``.  Inputs that
    arrive while it is busy are skipped (counted in ``skipped``).

    ``history`` > 0 keeps that many outputs by source frame_id, so a replay
    can reproduce which output was paired with which frame.
    """

    def __init__(self, module: Module, source: Topic, name: Optional[str] = None,
                 history: int = 0):
        super().__init__(module, name)
        self._sub = source.subscribe_latest()
        self.history_len = history
        self.history: 'collections.OrderedDict[int, Any]' = collections.OrderedDict()
        self._history_cond = threading.Condition()

    @property
    def skipped(self) -> int:
        return self._sub.skipped

    @property
    def pending(self) -> int:
        return self._sub.pending()

    def _run(self):
        while self.running:
            item = self._sub.take(0.05)
            if item is None:
                continue
            self._busy = True
            try:
                self._apply_updates()
                t0 = now_ns()
                try:
                    out = self.module.step(item)
                except Exception as e:  # keep running; error is counted and logged
                    self._record_error(e)
                    continue
                self.last_step_ns = now_ns() - t0
                self.processed += 1
                if out is not None:
                    self._emit(out, item)
                    if self.history_len:
                        fid, _ = _frame_of(item)
                        with self._history_cond:
                            self.history[fid] = self.value.read()
                            while len(self.history) > self.history_len:
                                self.history.popitem(last=False)
                            self._history_cond.notify_all()
            finally:
                self._busy = False

    def wait_for(self, frame_id: int, timeout: float = 5.0) -> Optional[Latest]:
        """Replay: block until the output for *frame_id* exists (needs ``history``)."""
        end = time.monotonic() + timeout
        with self._history_cond:
            while frame_id not in self.history:
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self._history_cond.wait(left)
            return self.history[frame_id]


class AsyncLossless(_AsyncBase):
    """
    Run *module* on its own thread on **every** item of *source*, in order.

    Everything that arrived since the last run is processed as one batch with
    ``module.step_batch``.  Outputs are published on ``self.output`` and the
    newest is kept in ``self.value``.  ``lag`` (now - t_capture of the last
    item processed) and ``backlog`` are reported; queue overflow is an error.
    """

    def __init__(self, module: Module, source: Topic, name: Optional[str] = None,
                 capacity: int = 100_000, lag_warning_ms: float = 20.0):
        super().__init__(module, name)
        self._sub = source.subscribe_lossless(capacity)
        self.batches = 0
        self.max_batch = 0
        self.lag_warning_ns = lag_warning_ms * 1e6   # float: inf disables
        self.lag_warnings = 0
        self._next_lag_warn = 0.0

    @property
    def pending(self) -> int:
        return self._sub.pending()

    @property
    def backlog(self) -> int:
        return self._sub.pending()

    @property
    def overflow(self) -> int:
        return self._sub.overflow

    def _run(self):
        while self.running or self._sub.pending():
            items = self._sub.take_all(0.05)
            if not items:
                continue
            self._busy = True
            try:
                self._apply_updates()
                self.batches += 1
                self.max_batch = max(self.max_batch, len(items))
                t0 = now_ns()
                try:
                    outs = self.module.step_batch(items)
                except Exception as e:
                    self._record_error(e)
                    continue
                self.last_step_ns = now_ns() - t0
                self.processed += len(items)
                for out in outs or ():
                    self._emit(out, items[-1])
                _, tcap = _frame_of(items[-1])
                if tcap:
                    lag = now_ns() - tcap
                    self.last_lag_ns = lag
                    self.max_lag_ns = max(self.max_lag_ns, lag)
                    if lag > self.lag_warning_ns:
                        self.lag_warnings += 1
                        if time.monotonic() >= self._next_lag_warn:
                            self._next_lag_warn = time.monotonic() + 10.0
                            warnings.warn(f"[{self.name}] lag {lag / 1e6:.1f} ms "
                                          f"(backlog {self.backlog})", RuntimeWarning, stacklevel=2)
            finally:
                self._busy = False


class ForkJoin:
    """Parallel branches on the same frame (Bonsai ``Zip``).  Reserved, not implemented."""

    def __init__(self, *_, **__):
        raise NotImplementedError(
            "Fork-join is not implemented: it only helps for steps that release the GIL "
            "and nothing in the pipeline needs it yet (see the recommendation, rule 5).")


# ---------------------------------------------------------------------------
# Frame log
# ---------------------------------------------------------------------------

class _Column:
    """A growable column stored in fixed-size NumPy chunks."""
    CHUNK = 8192

    def __init__(self, dtype, fill, n_before: int):
        self.dtype = dtype
        self.fill = fill
        self.chunks: list = []
        self.n = 0
        if n_before:
            self.extend_fill(n_before)

    def _ensure(self):
        if self.n == len(self.chunks) * self.CHUNK:
            self.chunks.append(np.full(self.CHUNK, self.fill, dtype=self.dtype))

    def append(self, v):
        self._ensure()
        if self.dtype != np.float64 and isinstance(v, (float, np.floating)) and not float(v).is_integer():
            self._upcast()
        self.chunks[-1][self.n % self.CHUNK] = v
        self.n += 1

    def _upcast(self):
        """Integer column that received a fractional value: convert to float64 (-1 -> NaN)."""
        new = []
        for c in self.chunks:
            f = c.astype(np.float64)
            f[c == -1] = np.nan
            new.append(f)
        self.chunks = new
        self.dtype = np.float64
        self.fill = np.nan

    def extend_fill(self, k: int):
        for _ in range(k):
            self._ensure()
            self.n += 1   # chunk already holds the fill value

    def array(self) -> np.ndarray:
        if not self.chunks:
            return np.zeros(0, dtype=self.dtype)
        return np.concatenate(self.chunks)[:self.n]


class FrameLog:
    """
    One compact row per processed frame, stored as columns.

    ``log(row)`` only appends to a queue (it never blocks the caller); a
    writer thread moves rows into chunked NumPy columns.  Integer columns use
    -1 for missing values, float columns NaN.  Error messages are kept
    separately in ``errors`` as ``(frame_id, message)``.

    Memory: about 8 bytes per column per frame (e.g. 30 columns at 210 fps
    ~ 180 MB per hour).
    """

    def __init__(self, capacity: int = 200_000):
        self._q = LosslessSubscription(capacity, name='frame_log')
        self._cols: Dict[str, _Column] = {}
        self._n = 0
        self._lock = threading.Lock()
        self.errors: List[tuple] = []
        self._thread: Optional[threading.Thread] = None
        self.running = False

    @property
    def overflow(self) -> int:
        return self._q.overflow

    def log(self, row: dict) -> None:
        self._q.put(row)

    def start(self):
        if self._thread is None:
            self.running = True
            self._thread = threading.Thread(target=self._run, name='frame_log', daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 2.0):
        self.running = False
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
        self.flush()

    def _run(self):
        while self.running:
            rows = self._q.take_all(0.1)
            if rows:
                self._write(rows)

    def flush(self):
        """Move queued rows into the columns now (from any thread)."""
        rows = self._q.take_all(0)
        if rows:
            self._write(rows)

    def _write(self, rows):
        with self._lock:
            for row in rows:
                err = row.pop('error_message', None)
                if err:
                    self.errors.append((row.get('frame_id', -1), err))
                for k, v in row.items():
                    col = self._cols.get(k)
                    if col is None:
                        if isinstance(v, (bool, np.bool_)):
                            col = _Column(np.int8, -1, self._n)
                        elif isinstance(v, (int, np.integer)):
                            col = _Column(np.int64, -1, self._n)
                        else:
                            col = _Column(np.float64, np.nan, self._n)
                        self._cols[k] = col
                    if v is None:
                        v = np.nan if col.dtype == np.float64 else -1
                    elif col.dtype != np.float64 and isinstance(v, float) and math.isnan(v):
                        v = -1
                    col.append(v)
                self._n += 1
                for col in self._cols.values():
                    if col.n < self._n:
                        col.extend_fill(self._n - col.n)

    def __len__(self):
        self.flush()
        return self._n

    def columns(self) -> List[str]:
        self.flush()
        with self._lock:
            return list(self._cols)

    def array(self, name: str) -> np.ndarray:
        self.flush()
        with self._lock:
            col = self._cols.get(name)
            return col.array() if col is not None else np.zeros(0)

    def arrays(self) -> Dict[str, np.ndarray]:
        self.flush()
        with self._lock:
            return {k: c.array() for k, c in self._cols.items()}

    def save(self, h5group) -> None:
        """Write every column as a dataset of *h5group* (plus an ``errors`` table)."""
        for k, v in self.arrays().items():
            h5group.create_dataset(k, data=v)
        if self.errors:
            fids = np.array([e[0] for e in self.errors], dtype=np.int64)
            msgs = np.array([e[1] for e in self.errors], dtype=object)
            g = h5group.create_group('errors')
            g.create_dataset('frame_id', data=fids)
            import h5py
            g.create_dataset('message', data=msgs, dtype=h5py.string_dtype())


# ---------------------------------------------------------------------------
# Main chain
# ---------------------------------------------------------------------------

class MainChain:
    """
    The clocked chain of one camera.

    Args:
        source: a ``ResultBus`` subscription of captured frames (``ResultRingBuffer``).
        name: chain name (used for the output topic and the log).
        fps: camera frame rate, for the time budget (can be set later).
        budget_fraction: budget as a fraction of the frame interval (default 0.7).
        mode: ``'live'`` (take the newest frame; skipped frames are counted) or
              ``'replay'`` (process every frame in order).
        frame_log: a ``FrameLog`` that receives one row per frame (optional).
        merge_plan: replay only: ``{frame_id: {source name: source frame_id}}``
              recorded in a previous run, so ``read_latest`` reproduces it.
        process_every: process only frames with ``frame_id % process_every ==
              0`` (default 1: every frame).  For tracking slower than the
              camera, e.g. 3 on a 210 fps camera tracks at 70 fps; the
              recorders still get every frame.  Frames left out this way are
              counted in ``decimated``, not ``skipped`` (which counts frames
              lost because the chain fell behind).  The frames kept are on a
              fixed frame_id grid, so their intervals stay regular and a
              replay keeps the same ones.
    """

    def __init__(self, source, name: str = 'main', fps: Optional[float] = None,
                 budget_fraction: float = 0.7, mode: str = 'live',
                 frame_log: Optional[FrameLog] = None,
                 merge_plan: Optional[Dict[int, Dict[str, int]]] = None,
                 fail_fast: bool = False, process_every: int = 1):
        if mode not in ('live', 'replay'):
            raise ValueError("mode must be 'live' or 'replay'")
        self.source = source
        self.name = name
        self.mode = mode
        self.fail_fast = fail_fast
        self.budget_fraction = budget_fraction
        self.fps = fps
        self.frame_log = frame_log
        self.merge_plan = merge_plan or {}
        self.modules: List[Module] = []
        self.sinks: List[Callable] = []
        self.latest_sources: Dict[str, AsyncLatest] = {}
        self._build_lock = threading.Lock()
        self.output = Topic(name)
        self.last_packet = LatestValue()

        self.process_every = max(1, int(process_every))
        self.processed = 0
        self.skipped = 0
        self.decimated = 0
        self.errors = 0
        self.budget_exceeded = 0
        self._totals = collections.deque(maxlen=1000)
        self._updates = collections.deque()
        self._next_budget_check = 200
        self._next_budget_warn = 0.0
        self.running = False
        self._busy = False
        self._thread: Optional[threading.Thread] = None
        self.error: Optional[BaseException] = None

    # -- building ------------------------------------------------------------

    def add(self, module: Module) -> Module:
        """
        Connect *module* inline (runs on every processed frame, in order).

        Safe while the chain is running: the module is started and takes
        effect from the next frame (the module list is replaced, not mutated).
        """
        with self._build_lock:
            if any(m.name == module.name for m in self.modules):
                raise ValueError(f"duplicate module name '{module.name}'")
            if self.running:
                module.start()
            self.modules = self.modules + [module]
        return module

    def has_module(self, name: str) -> bool:
        return any(m.name == name for m in self.modules)

    def add_parallel(self, modules: Sequence[Module]):
        ForkJoin(modules)   # raises NotImplementedError

    def add_sink(self, fn: Callable[[FramePacket], None]) -> None:
        """Call *fn(packet)* after the modules, on the chain thread (must be fast)."""
        with self._build_lock:
            self.sinks = self.sinks + [fn]

    def add_latest_source(self, conn: AsyncLatest) -> None:
        """Allow inline modules to read *conn*'s output with ``packet.read_latest``."""
        self.latest_sources[conn.name] = conn

    def update(self, module_name: str, **params) -> None:
        """Change a module's parameters before the next frame (thread-safe)."""
        self._updates.append((module_name, params))

    def module(self, name: str) -> Module:
        for m in self.modules:
            if m.name == name:
                return m
        raise KeyError(name)

    @property
    def budget_ns(self) -> Optional[int]:
        """Time budget per processed frame: a fraction of the interval between processed frames."""
        if not self.fps:
            return None
        return int(self.budget_fraction * 1e9 * self.process_every / self.fps)

    # -- merges ----------------------------------------------------------------

    def read_latest(self, name: str, packet: FramePacket) -> Optional[Latest]:
        conn = self.latest_sources[name]
        planned = self.merge_plan.get(packet.frame_id, {}).get(name)
        if planned is not None and planned >= 0:
            item = conn.wait_for(planned)
        else:
            item = conn.value.read()
        if item is None:
            packet.merges[name] = (-1, -1)
        else:
            fid = item.frame_id if item.frame_id is not None else -1
            packet.merges[name] = (fid, packet.t_capture_ns - (item.t_capture_ns or packet.t_capture_ns))
        return item

    # -- running ---------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        set_switch_interval()
        for m in self.modules:
            m.start()
        self.running = True
        self._thread = threading.Thread(target=self._run, name=f'chain:{self.name}', daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self.running = False
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
        for m in self.modules:
            m.stop()

    @property
    def idle(self) -> bool:
        return not self._busy and self.source.empty()

    def _selected(self, msg) -> bool:
        k = self.process_every
        return k <= 1 or msg.frame_id is None or msg.frame_id % k == 0

    def _next_frame(self):
        """The next frame to process (live: the newest one on the grid), or None."""
        import queue
        try:
            msg = self.source.get(timeout=0.05)
        except queue.Empty:
            return None
        if self.mode == 'live':
            # Newest frame; older selected frames are 'skipped' (the chain fell
            # behind), frames off the process_every grid are 'decimated'.
            chosen = msg if self._selected(msg) else None
            if chosen is None:
                self.decimated += 1
            while True:
                try:
                    msg = self.source.get_nowait()
                except queue.Empty:
                    break
                if self._selected(msg):
                    if chosen is not None:
                        self.skipped += 1
                    chosen = msg
                else:
                    self.decimated += 1
            return chosen
        if not self._selected(msg):
            self.decimated += 1
            return None
        return msg

    def _run(self):
        try:
            while self.running:
                msg = self._next_frame()
                if msg is None:
                    continue
                self._busy = True
                try:
                    self.process(Frame.from_result(msg))
                finally:
                    self._busy = False
        except BaseException as e:   # fail_fast
            self.error = e
            self.running = False

    def _apply_updates(self) -> list:
        applied = []
        while self._updates:
            name, params = self._updates.popleft()
            try:
                self.module(name).update(**params)
            except Exception as e:   # a bad parameter must not stop the chain
                if self.fail_fast:
                    raise
                self.errors += 1
                warnings.warn(f"[{self.name}] update of '{name}' {params} failed: "
                              f"{type(e).__name__}: {e}", RuntimeWarning, stacklevel=2)
                continue
            applied.append(name)
        return applied

    def process(self, frame: Frame) -> FramePacket:
        """Run the chain on one frame (normally called by the chain thread)."""
        t_start = now_ns()
        applied = self._apply_updates()
        packet = FramePacket(frame, chain=self)
        probes.stamp(f'{self.name}.start', frame.frame_id, t_start)
        modules = self.modules
        for m in modules:
            t0 = now_ns()
            try:
                out = m.step(packet)
            except Exception as e:
                if self.fail_fast:
                    raise
                self.errors += 1
                packet.error = f"{m.name}: {type(e).__name__}: {e}"
                if self.errors == 1:
                    warnings.warn(f"[{self.name}] frame {frame.frame_id}: {packet.error}",
                                  RuntimeWarning, stacklevel=2)
                packet.timings[m.name] = (t0, now_ns())
                break
            packet.timings[m.name] = (t0, now_ns())
            packet.results[m.name] = out
        t_end = now_ns()
        probes.stamp(f'{self.name}.end', frame.frame_id, t_end)
        self._check_budget(t_end - t_start)
        self.processed += 1

        for fn in self.sinks:
            try:
                fn(packet)
            except Exception as e:
                if self.fail_fast:
                    raise
                self.errors += 1
                if packet.error is None:
                    packet.error = f"sink: {type(e).__name__}: {e}"
        self.last_packet.write(packet, frame.frame_id, frame.t_capture_ns)
        self.output.publish(packet)
        if self.frame_log is not None:
            self.frame_log.log(self._row(packet, t_start, t_end, applied, modules))
        return packet

    def _check_budget(self, total_ns):
        self._totals.append(total_ns)
        budget = self.budget_ns
        if budget is None or self.processed < self._next_budget_check:
            return
        self._next_budget_check = self.processed + 200
        p99 = float(np.percentile(np.fromiter(self._totals, dtype=np.int64), 99))
        if p99 > budget:
            self.budget_exceeded += 1
            if time.monotonic() >= self._next_budget_warn:
                self._next_budget_warn = time.monotonic() + 30.0
                slowest = self.step_summary()
                warnings.warn(
                    f"[{self.name}] main chain p99 {p99 / 1e6:.2f} ms exceeds its budget "
                    f"{budget / 1e6:.2f} ms ({self.budget_fraction:.0%} of the frame interval). "
                    f"Step means (ms): {slowest}. Move slow modules to an async connection.",
                    RuntimeWarning, stacklevel=2)

    def step_summary(self) -> Dict[str, float]:
        """Mean step time (ms) of each module over the last logged frames."""
        out = {}
        if self.frame_log is None:
            return out
        for m in self.modules:
            v = self.frame_log.array(f'dur_us.{m.name}')
            if len(v):
                out[m.name] = round(float(np.nanmean(v[-1000:])) / 1000.0, 3)
        return out

    def _row(self, packet: FramePacket, t_start, t_end, applied, modules=None) -> dict:
        f = packet.frame
        row = {
            'frame_id': f.frame_id,
            'camera_frame_id': -1 if f.camera_frame_id is None else f.camera_frame_id,
            't_capture_ns': f.t_capture_ns,
            't_capture_source': f.t_capture_source,
            't_arrival_ns': f.t_arrival_ns,
            'wall_time': float(f.wall_time),
            't_chain_start_ns': t_start,
            't_chain_end_ns': t_end,
            'skipped_total': self.skipped,
            'error': packet.error is not None,
        }
        if packet.error:
            row['error_message'] = packet.error
        if applied:
            row['params_changed'] = True
        if packet.events:
            row['events'] = len(packet.events)
        for m in (self.modules if modules is None else modules):
            t = packet.timings.get(m.name)
            if t is not None:
                row[f'dur_us.{m.name}'] = (t[1] - t[0]) / 1000.0
            if m.name in packet.results:
                try:
                    for k, v in m.log_fields(packet.results[m.name]).items():
                        row[f'{m.name}.{k}'] = v
                except Exception:
                    pass
        for name, (fid, age) in packet.merges.items():
            row[f'merge.{name}.frame_id'] = int(fid)
            row[f'merge.{name}.age_us'] = age / 1000.0 if age >= 0 else math.nan
        return row


def merge_plan_from_log(arrays: Dict[str, np.ndarray]) -> Dict[int, Dict[str, int]]:
    """Build a replay ``merge_plan`` from a frame log's columns."""
    plan: Dict[int, Dict[str, int]] = {}
    fids = arrays.get('frame_id')
    if fids is None:
        return plan
    for col, v in arrays.items():
        if col.startswith('merge.') and col.endswith('.frame_id'):
            name = col[len('merge.'):-len('.frame_id')]
            for fid, src in zip(fids, v):
                if src >= 0:
                    plan.setdefault(int(fid), {})[name] = int(src)
    return plan
