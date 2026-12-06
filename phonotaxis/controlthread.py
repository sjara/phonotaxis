"""
A thread for the state machine, so events don't wait for the GUI.

``ControlThread.adopt(state_machine)`` moves the machine and its timers to a
dedicated thread running a Qt event loop.  Afterwards:

* events posted from any thread (``state_machine.post_event`` /
  ``process_input``) are queued to the control thread and processed in order
  with the state timers, without passing through the GUI thread;
* control calls from other threads (``set_state_matrix``, ``start``,
  ``stop``, ``force_state``, ``pause``/``resume``, ...) are marshalled to the
  control thread and block until done, so callers see the same synchronous
  behaviour as before;
* signals to objects living in the GUI thread (controller logging, the
  Arduino and emulator output slots, widgets) are delivered queued, in that
  thread.  Arduino writes therefore stay on the thread that already did them:
  no serial access is added on the control thread.  Plain callables
  connected to ``integerOutput`` (``StreamingSoundPlayer.play``/``trigger``,
  ``SoundPlayer.play``) run directly on the control thread.

``release`` moves the machine back to the calling thread and stops the
control thread.
"""

import threading

from PyQt6 import QtCore


class ControlThread(QtCore.QThread):
    """Runs a Qt event loop for the state machine."""

    def __init__(self, name: str = 'control', parent=None):
        super().__init__(parent)
        self.setObjectName(name)
        self.py_ident = None
        self._running = threading.Event()

    def run(self):
        self.py_ident = threading.get_ident()
        self._running.set()
        self.exec()

    def adopt(self, state_machine) -> None:
        """Start the thread (if needed) and move *state_machine* (and its timers) to it.

        Call from the thread the machine currently lives in."""
        if not self.isRunning():
            self.start()
        self._running.wait(5.0)
        state_machine.moveToThread(self)
        state_machine._owner_ident = self.py_ident

    def release(self, state_machine, timeout_ms: int = 2000) -> None:
        """Move *state_machine* back to the calling thread, then stop this thread."""
        if self.isRunning() and state_machine._owner_ident == self.py_ident:
            target = QtCore.QThread.currentThread()     # the caller is a Qt thread (GUI)
            caller = threading.get_ident()

            def job():
                state_machine.state_timer.stop()
                for t in state_machine.extra_timers:
                    t.stop()
                state_machine.moveToThread(target)
                state_machine._owner_ident = caller
            state_machine._call_blocking.emit(job)
        self.quit()
        self.wait(timeout_ms)
