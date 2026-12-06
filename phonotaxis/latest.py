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
