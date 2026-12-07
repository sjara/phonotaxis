"""
Shared scaffolding of the pipeline examples: command-line options, the video
source, and a small window (video, status, log, keys).

It holds only plumbing.  The code that shows each module is in the
example itself.

Every example accepts:

    --source SPEC   where frames come from (phonotaxis.sources): mouse (default,
                    or config.VIDEO_SOURCE), synthetic[:figure8|circle|still],
                    synthetic-host, cv2:0, file:PATH, replay:PATH, aravis:0, pyspin:0
    --fps F         frame rate (simulated cameras; requested from real ones)
    --duration S    close after S seconds (0: run until the window is closed)

At exit each example prints one line ``RESULT {...}`` (JSON) with its key
numbers; tests/test_examples.py checks them.
"""

import argparse
import json
import os
import signal
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from PyQt6 import QtCore, QtGui, QtWidgets  # noqa: E402

from phonotaxis import gcguard  # noqa: E402
from phonotaxis.simsources import SimulatedCamera  # noqa: E402
from phonotaxis.sources import default_source_spec, is_replay, open_source  # noqa: E402
from phonotaxis.videomodule import VideoThread  # noqa: E402
from phonotaxis.widgets.video_widget import VideoWidget  # noqa: E402


def parser(doc: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=doc, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--source', default=default_source_spec(),
                   help="video source (default: %(default)s); see phonotaxis/sources.py")
    p.add_argument('--fps', type=float, default=None,
                   help='frame rate (simulated cameras default to 210)')
    p.add_argument('--duration', type=float, default=0.0,
                   help='close after this many seconds (0: run until closed)')
    p.add_argument('--threshold', type=int, default=None, help='tracker threshold (0-255)')
    p.add_argument('--minarea', type=int, default=None, help='tracker minimum area (px)')
    return p


def make_video_thread(args, tracking: bool = True, **kw) -> VideoThread:
    """A ``VideoThread`` on ``args.source`` (not started)."""
    source = open_source(args.source, fps=args.fps)
    vt = VideoThread(source, tracking=tracking, replay=is_replay(args.source), **kw)
    if args.threshold is not None:
        vt.set_threshold(args.threshold)
    if args.minarea is not None:
        vt.set_minarea(args.minarea)
    return vt


def report(**values) -> None:
    """Print the example's key numbers as one machine-readable line."""
    print('RESULT ' + json.dumps(values, default=lambda v: float(v) if hasattr(v, '__float__') else str(v)),
          flush=True)


class ExampleWindow(QtWidgets.QMainWindow):
    """
    Video on the left; a status panel, the key list and a log on the right.

    Subclasses add their modules to ``self.video_thread`` before calling
    ``self.start()``, update ``self.set_status(text)`` from timers
    (``self.every(ms, fn)``), register keys with ``self.key('r', 'reset', fn)``
    and print their summary in ``finish()``.
    """

    def __init__(self, title: str, args, video_thread: VideoThread = None, intro: str = ''):
        super().__init__()
        self.args = args
        self.setWindowTitle(title)
        self.video_thread = video_thread
        self._keys = {}
        self._timers = []
        self._finished = False
        self.t_start = time.perf_counter()

        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        layout = QtWidgets.QHBoxLayout(central)
        self.video_widget = VideoWidget()
        layout.addWidget(self.video_widget, stretch=3)

        side = QtWidgets.QVBoxLayout()
        layout.addLayout(side, stretch=2)
        mono = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)
        self.intro = QtWidgets.QLabel(intro)
        self.intro.setWordWrap(True)
        side.addWidget(self.intro)
        self.status = QtWidgets.QLabel('')
        self.status.setFont(mono)
        self.status.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)
        self.status.setMinimumWidth(380)
        side.addWidget(self.status, stretch=1)
        self.keys_label = QtWidgets.QLabel('')
        self.keys_label.setFont(mono)
        side.addWidget(self.keys_label)
        self.log_view = QtWidgets.QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setFont(mono)
        self.log_view.setMaximumBlockCount(500)
        side.addWidget(self.log_view, stretch=2)

        if video_thread is not None:
            src = video_thread.video_source
            if isinstance(src, SimulatedCamera) and src.motion == 'mouse':
                self.video_widget.connect_mouse_source(src)
                self.intro.setText(intro + '\n\nMove the mouse over the video: the dark blob follows it.')
            video_thread.frame_processed.connect(self._on_frame)
            video_thread.camera_error_signal.connect(lambda m: self.log(f'camera error: {m}'))

        self.key('q', 'quit', self.close)
        if args.duration and args.duration > 0:
            QtCore.QTimer.singleShot(int(args.duration * 1000), self.close)

    # -- helpers for the examples ---------------------------------------------------

    def start(self):
        if self.video_thread is not None:
            self.video_thread.start()

    def every(self, ms: int, fn):
        t = QtCore.QTimer(self)
        t.timeout.connect(fn)
        t.start(ms)
        self._timers.append(t)
        return t

    def key(self, char: str, description: str, fn):
        self._keys[char] = (description, fn)
        self.keys_label.setText('\n'.join(f'[{k}] {d}' for k, (d, _) in self._keys.items()))

    def log(self, msg: str):
        print(msg, flush=True)
        self.log_view.appendPlainText(msg)

    def set_status(self, text: str):
        self.status.setText(text)

    def elapsed(self) -> float:
        return time.perf_counter() - self.t_start

    # -- to override -----------------------------------------------------------------

    def finish(self):
        """Called once at exit, after the video thread stopped: print the summary."""

    # -- Qt ----------------------------------------------------------------------------

    def _on_frame(self, timestamp, frame, points, contour):
        self.video_widget.display_frame(frame, points, contour=contour)

    def keyPressEvent(self, event):
        k = self._keys.get(event.text())
        if k is not None:
            k[1]()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event):
        if not self._finished:
            self._finished = True
            for t in self._timers:
                t.stop()
            if self.video_thread is not None and self.video_thread.isRunning():
                self.video_thread.stop()
            self.finish()
        event.accept()


def run(make_window) -> None:
    """Create the Qt application, show ``make_window()``, run until it closes."""
    app = QtWidgets.QApplication(sys.argv[:1])
    gcguard.install(app)
    window = make_window()
    window.resize(1200, 640)
    window.show()
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    app.exec()
