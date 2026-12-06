"""
Inter-worker result pub/sub channel.

Provides a lightweight, thread-safe mechanism for ProcessWorkers to
share results with downstream workers without direct coupling.
No Qt dependencies.
"""

import threading
import queue
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Any


@dataclass
class WorkerResult:
    """
    Generic container for a worker's output.

    Attributes:
        timestamp: Wall-clock (``time.time()``) time at which the source frame
              was captured.  Kept on the wall clock for saved data.
        data: Strategy-specific payload dict (e.g., processed_frame,
              points, contour, orientations for contour tracking).
        worker_name: Identifies the source worker for routing.
        frame_id: Pipeline frame number assigned by the capture worker
              (increases by one per captured frame).  None for results not
              derived from a captured frame.
        meta: Per-frame clock metadata from capture: ``t_capture_ns``,
              ``t_capture_source`` (a ``timing.CaptureClock``), ``t_arrival_ns``,
              ``hw_timestamp_ns``, ``camera_frame_id``.  Shared (not copied)
              by results derived from the same frame; treat as read-only.
    """
    timestamp: float
    data: Dict[str, Any]
    worker_name: str
    frame_id: Optional[int] = None
    meta: Dict[str, Any] = field(default_factory=dict)


class ResultRingBuffer:
    """
    Lock-protected circular ring buffer for WorkerResult objects.
    Adopts the same circular buffer logic as SharedFrameBuffer.
    """
    def __init__(self, capacity: int):
        self._capacity = capacity
        self._buffer = [None] * capacity
        self._write_idx = 0
        self._read_idx = 0
        self._items_available = 0
        self._lock = threading.Lock()
        self._event = threading.Event()
        #: Number of items overwritten before they were read.
        self.dropped = 0

    @property
    def capacity(self) -> int:
        return self._capacity

    def put_nowait(self, item: WorkerResult) -> bool:
        """Write an item to the buffer. If full, overwrite the oldest item (counted in ``dropped``)."""
        with self._lock:
            self._buffer[self._write_idx] = item
            self._write_idx = (self._write_idx + 1) % self._capacity
            
            if self._items_available < self._capacity:
                self._items_available += 1
            else:
                self._read_idx = (self._read_idx + 1) % self._capacity
                self.dropped += 1
                
            self._event.set()
        return True

    def get(self, timeout: Optional[float] = None) -> WorkerResult:
        """Blocking read with optional timeout. Raises queue.Empty on timeout."""
        if timeout is not None:
            if self._event.wait(timeout):
                res = self.get_nowait()
                if res is not None:
                    return res
            raise queue.Empty()
        else:
            # Infinite wait
            while True:
                with self._lock:
                    if self._items_available > 0:
                        break
                self._event.wait(0.01)
            res = self.get_nowait()
            if res is not None:
                return res
            raise queue.Empty()

    def get_nowait(self) -> WorkerResult:
        """Non-blocking read. Raises queue.Empty if empty."""
        with self._lock:
            if self._items_available == 0:
                raise queue.Empty()
            
            item = self._buffer[self._read_idx]
            self._buffer[self._read_idx] = None  # Allow GC
            
            self._read_idx = (self._read_idx + 1) % self._capacity
            self._items_available -= 1
            
            if self._items_available == 0:
                self._event.clear()
                
            return item

    def empty(self) -> bool:
        with self._lock:
            return self._items_available == 0

    def full(self) -> bool:
        with self._lock:
            return self._items_available == self._capacity


class ResultBus:
    """
    Thread-safe pub/sub channel for inter-worker result sharing.

    Publishers push WorkerResult objects; subscribers receive copies
    via bounded ResultRingBuffers. When a subscriber's buffer is full
    the oldest item is overwritten (drop-oldest policy) and counted in
    that buffer's ``dropped`` attribute.
    """

    def __init__(self):
        self._subscribers: Dict[str, List[ResultRingBuffer]] = {}
        self._lock = threading.Lock()

    def subscribe(self, worker_name: str, maxsize: int = 4) -> ResultRingBuffer:
        """
        Subscribe to results published by *worker_name*.

        Args:
            worker_name: Name of the upstream worker to listen to.
            maxsize: Bounded buffer capacity.

        Returns:
            A ``ResultRingBuffer`` that will receive ``WorkerResult`` objects.
        """
        q = ResultRingBuffer(capacity=maxsize)
        with self._lock:
            self._subscribers.setdefault(worker_name, []).append(q)
        return q

    def drop_counts(self) -> Dict[str, List[int]]:
        """Overwritten-item counts of every subscription, by publisher name."""
        with self._lock:
            return {name: [q.dropped for q in subs] for name, subs in self._subscribers.items()}

    def publish(self, result: WorkerResult):
        """
        Push *result* to every subscriber of ``result.worker_name``.
        """
        with self._lock:
            subs = self._subscribers.get(result.worker_name, [])
        for q in subs:
            q.put_nowait(result)


class SharedBuffer:
    """
    Lock-protected circular buffer for a ProcessWorker to pass results back
    to the coordinator.  Stores ``WorkerResult`` objects.

    Unlike ``ResultRingBuffer`` (which is a self-contained pub/sub subscriber
    queue), ``SharedBuffer`` is a simple point-to-point channel: one worker
    writes, one consumer polls.  The signaling ``threading.Event`` is injected
    externally so the coordinator can multiplex several workers on one wake
    signal.
    """
    def __init__(self, capacity: int = 1, event: Optional[threading.Event] = None):
        self._capacity = capacity
        self._buffer = [None] * capacity
        self._write_idx = 0
        self._read_idx = 0
        self._items_available = 0
        self._lock = threading.Lock()
        self._event = event

    def set_event(self, event: threading.Event):
        """Set a shared event to notify when a result is written."""
        with self._lock:
            self._event = event

    def try_write_result(self, result: WorkerResult):
        """Write a ``WorkerResult`` into the buffer (overwrites oldest if full)."""
        with self._lock:
            self._buffer[self._write_idx] = result
            self._write_idx = (self._write_idx + 1) % self._capacity

            if self._items_available < self._capacity:
                self._items_available += 1
            else:
                self._read_idx = (self._read_idx + 1) % self._capacity

            if self._event is not None:
                self._event.set()

    def try_read_result(self) -> Optional[WorkerResult]:
        """Non-blocking read.  Returns ``None`` if the buffer is empty."""
        with self._lock:
            if self._items_available == 0:
                return None
            res = self._buffer[self._read_idx]
            self._buffer[self._read_idx] = None  # Allow GC

            self._read_idx = (self._read_idx + 1) % self._capacity
            self._items_available -= 1
            return res
