"""
Task logic: the paradigm's rules, ``Observation`` -> ``TaskOutput``.

A paradigm subclasses ``TaskLogic`` and implements ``step(obs)``.  Task logic
owns the rule (contingency, points, targets) **and** its edge detection
(hysteresis, dwell times), so no latch is left in the GUI thread.  It emits
events without looking at the state machine's current state: the state
matrix decides which events matter in which state.

Rules for ``step``:

* use only ``obs.t_capture_ns`` / ``obs.t_capture_s`` for time, never the
  wall clock, so a replay gives the same outputs;
* NumPy or ``@njit(nogil=True)`` for per-frame math; no I/O, no GUI calls.

Commands from the controller or the paradigm (``set_target``, ``reset``, new
thresholds) go through ``command(name, **kw)``.  They are thread-safe, are
applied before the next observation is processed, and are recorded in
``command_log`` with the ``frame_id`` from which they took effect.  A command
``name`` calls the method ``on_<name>(**kw)``.

The connection is async lossless by default (``VideoThread.add_task``): every
observation is processed, in order, on the task's own thread, and the
outputs are independent of how observations were batched.

Task variables (``TaskOutput.vars``) go to the task's log, one row per
observation keyed by ``frame_id``; events go to the event sink.
"""

import collections
import threading
from typing import Any, Dict, List, Optional, Sequence

from .pipeline import Observation, TaskOutput


class TaskLogic:
    """Base class of a paradigm's task logic."""

    name: str = 'task'

    def __init__(self, name: Optional[str] = None):
        if name is not None:
            self.name = name
        self._commands = collections.deque()
        self._cmd_lock = threading.Lock()
        self.command_log: List[tuple] = []    # (frame_id, name, kwargs)

    # -- to implement -------------------------------------------------------------

    def declare_events(self) -> List[str]:
        """Names of the events this task can emit (to build the ``StateMatrix`` inputs)."""
        return []

    def step(self, obs: Observation) -> TaskOutput:
        raise NotImplementedError

    # -- commands -------------------------------------------------------------------

    def command(self, name: str, **kw) -> None:
        """Queue a command; applied before the next observation (any thread)."""
        if not callable(getattr(self, f'on_{name}', None)):
            raise ValueError(f"{type(self).__name__} has no command '{name}' (method on_{name})")
        with self._cmd_lock:
            self._commands.append((name, kw))

    def apply_commands(self, frame_id: int) -> None:
        while True:
            with self._cmd_lock:
                if not self._commands:
                    return
                name, kw = self._commands.popleft()
            getattr(self, f'on_{name}')(**kw)
            self.command_log.append((frame_id, name, dict(kw)))

    # -- Module protocol (used by the connection) -------------------------------------

    def process(self, obs: Observation) -> TaskOutput:
        """Apply pending commands, then ``step``."""
        self.apply_commands(obs.frame_id)
        out = self.step(obs)
        if out is None:
            out = TaskOutput(obs.frame_id, obs.t_capture_ns)
        for e in out.events:
            if e.t_capture_source < 0:
                e.t_capture_source = obs.t_capture_source
        return out

    def step_batch(self, xs: Sequence[Observation]) -> List[TaskOutput]:
        return [self.process(x) for x in xs]

    def update(self, **params) -> None:
        for k, v in params.items():
            setattr(self, k, v)

    def log_fields(self, out: TaskOutput) -> Dict[str, Any]:
        return dict(out.vars)

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class _TaskModule:
    """Adapter giving ``AsyncLossless`` a module whose ``step`` applies commands."""

    def __init__(self, task: TaskLogic):
        self.task = task
        self.name = task.name

    def step(self, obs):
        return self.task.process(obs)

    def step_batch(self, xs):
        return self.task.step_batch(xs)

    def update(self, **params):
        self.task.update(**params)

    def start(self):
        self.task.start()

    def stop(self):
        self.task.stop()


def run_task(task: TaskLogic, observations: Sequence[Observation]) -> List[TaskOutput]:
    """Run *task* synchronously over *observations* (tests, offline analysis)."""
    return task.step_batch(list(observations))
