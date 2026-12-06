"""
Run Python's cyclic garbage collector in the GUI thread only.

By default the collector runs in whichever thread happens to allocate when a
threshold is reached.  In a paradigm that is usually a pipeline thread
(capture, main chain, tasks, recorders, audio), which causes two problems:

* a collection there can destroy GUI-thread QObjects (widgets in reference
  cycles) off their thread, which can crash PyQt;
* a full collection pauses the real-time thread for milliseconds.

``GuiThreadGC`` disables automatic collection and collects from a QTimer in
the GUI thread instead (generation 0 at every tick, a full collection every
``full_every`` ticks).  ``gui.create_app`` installs it unless
``config.GC_IN_GUI_THREAD`` is False.
"""

import gc
import time

from PyQt6 import QtCore


class GuiThreadGC(QtCore.QObject):
    def __init__(self, interval_ms: int = 200, full_every: int = 50, parent=None):
        super().__init__(parent)
        self.interval_ms = interval_ms
        self.full_every = max(1, int(full_every))
        self.ticks = 0
        self.max_pause_ms = 0.0
        self._was_enabled = gc.isenabled()
        self._timer = QtCore.QTimer(self)
        self._timer.timeout.connect(self._collect)

    def start(self) -> 'GuiThreadGC':
        gc.disable()
        self._timer.start(self.interval_ms)
        return self

    def stop(self) -> None:
        self._timer.stop()
        if self._was_enabled:
            gc.enable()

    @QtCore.pyqtSlot()
    def _collect(self) -> None:
        self.ticks += 1
        t = time.perf_counter()
        gc.collect(2 if self.ticks % self.full_every == 0 else 0)
        self.max_pause_ms = max(self.max_pause_ms, (time.perf_counter() - t) * 1e3)


def install(app=None, interval_ms: int = 200, full_every: int = 50) -> GuiThreadGC:
    """Install on the running QApplication (call from the GUI thread)."""
    app = app or QtCore.QCoreApplication.instance()
    guard = GuiThreadGC(interval_ms, full_every, parent=app)
    return guard.start()
