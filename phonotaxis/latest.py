"""
A lock-free "latest value" slot for passing continuous values between threads.

One thread writes, any number of threads read.  Each write replaces a single
reference to an immutable ``Latest`` tuple, and each read loads that
reference, so in CPython neither side needs a lock and neither can block the
other.  Readers always get a consistent (seq, frame_id, t_capture, value)
combination, and can tell how old it is.

Used for the async-latest connections of the video pipeline (for example
sound-steering parameters read by the audio callback on every block).
"""

import bisect
import collections
import time
from typing import Any, NamedTuple, Optional


def _now_ns() -> int:
    return time.perf_counter_ns()


class Latest(NamedTuple):
    """One published value and where it came from."""
    seq: int                      # 1, 2, 3, ... per write
    value: Any
    frame_id: Optional[int]       # frame the value was computed from, if any
    t_capture_ns: Optional[int]   # capture time of that frame (perf_counter clock)
    t_write_ns: int               # when it was written (perf_counter clock)

    def age_ns(self, now_ns: Optional[int] = None) -> int:
        """Age relative to the frame's capture time if known, else to the write time."""
        ref = self.t_capture_ns if self.t_capture_ns is not None else self.t_write_ns
        return (_now_ns() if now_ns is None else now_ns) - ref


class LatestValue:
    """
    Single-writer, multi-reader slot holding the most recent ``Latest``.

    >>> slot = LatestValue()
    >>> slot.write({'azimuth': 0.3}, frame_id=12, t_capture_ns=t)   # producer
    >>> item = slot.read()                                          # consumer
    >>> item.value, item.frame_id, item.age_ns()
    """

    __slots__ = ('_item', '_seq')

    def __init__(self):
        self._item: Optional[Latest] = None
        self._seq = 0

    def write(self, value: Any, frame_id: Optional[int] = None,
              t_capture_ns: Optional[int] = None) -> Latest:
        """Publish *value*. Only one thread may call this."""
        self._seq += 1
        item = Latest(self._seq, value, frame_id, t_capture_ns, _now_ns())
        self._item = item   # single reference store: atomic for readers
        return item

    def read(self) -> Optional[Latest]:
        """The most recent ``Latest``, or None if nothing was written yet."""
        return self._item

    def clear(self) -> None:
        self._item = None


class LatestHistory(LatestValue):
    """
    A ``LatestValue`` that also keeps the last *maxlen* values, so a reader
    that runs behind the writer can ask for the value *of a given frame*:
    ``at(frame_id)`` returns the newest item written for that frame or an
    earlier one.

    Used for the tracked centroid: a recorder that crops around the animal
    may write frame N after tracking has reached frame N + 50 (it buffers);
    cropping N around the centroid of N + 50 would lead the animal.

    Single writer, frame_ids increasing.  ``at`` takes a snapshot of the
    history (one C-level copy, no lock).
    """
    __slots__ = ('_hist',)

    def __init__(self, maxlen: int = 1024):
        super().__init__()
        self._hist = collections.deque(maxlen=maxlen)

    def write(self, value: Any, frame_id: Optional[int] = None,
              t_capture_ns: Optional[int] = None) -> Latest:
        item = super().write(value, frame_id, t_capture_ns)
        if frame_id is not None:
            self._hist.append(item)
        return item

    def at(self, frame_id: Optional[int]) -> Optional[Latest]:
        """Newest item with ``item.frame_id <= frame_id``; the oldest kept if
        all are newer; the newest if *frame_id* is None; None if empty."""
        if frame_id is None:
            return self.read()
        hist = tuple(self._hist)
        if not hist:
            return self.read()
        i = bisect.bisect_right(hist, frame_id, key=lambda it: it.frame_id)
        return hist[i - 1] if i > 0 else hist[0]

    def clear(self) -> None:
        super().clear()
        self._hist.clear()
