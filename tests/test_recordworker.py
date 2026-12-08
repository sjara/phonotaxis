"""Tests for RecordWorker session handling and encoder fallback (requires ffmpeg + libx264)."""
import os
import shutil
import threading
import time

import cv2
import numpy as np
import pytest

from phonotaxis.resultbus import ResultBus, WorkerResult
from phonotaxis.videoworkers import RecordWorker, encoder_available, resolve_encoder

pytestmark = pytest.mark.skipif(
    shutil.which('ffmpeg') is None or not encoder_available('libx264'),
    reason='ffmpeg with libx264 is required',
)


def _frame_count(path):
    cap = cv2.VideoCapture(path)
    n = 0
    while cap.read()[0]:
        n += 1
    cap.release()
    return n


def _publish(bus, n, ts=None):
    for _ in range(n):
        bus.publish(WorkerResult(time.time() if ts is None else ts,
                                 {'frame': np.zeros((64, 64), dtype=np.uint8)}, 'capture'))
        time.sleep(0.002)


def _wait_drained(rec, timeout=2.0):
    end = time.time() + timeout
    while not rec._subscription_queue.empty() and time.time() < end:
        time.sleep(0.005)
    time.sleep(0.05)


def test_resolve_encoder_falls_back_when_encoder_unusable():
    assert not encoder_available('definitely_not_an_encoder')
    assert resolve_encoder('definitely_not_an_encoder') == 'libx264'
    assert resolve_encoder('libx264') == 'libx264'


def test_sessions_split_files_and_respect_capture_timestamps(tmp_path):
    bus = ResultBus()
    rec = RecordWorker(bus=bus, subscribe_to='capture')
    t = threading.Thread(target=rec.run, daemon=True)
    t.start()
    a, b, c = (str(tmp_path / f'{k}.mp4') for k in 'abc')

    # Frames captured before start_recording must not be written, even if still queued.
    _publish(bus, 3, ts=time.time() - 1.0)
    rec.start_recording(a, 30, encoder='libx264')
    assert rec.recording
    _publish(bus, 5)
    rec.stop_recording()
    assert not rec.recording
    _publish(bus, 2)                       # after stop: not written anywhere
    _wait_drained(rec)
    time.sleep(rec.stop_grace + 0.05)      # idle past grace -> file A finalised while running
    assert rec._current is None and _frame_count(a) == 5

    rec.start_recording(b, 30, encoder='libx264')
    _publish(bus, 3)
    rec.start_recording(c, 30, encoder='libx264')   # restart without stop -> new file
    _publish(bus, 4)
    rec.stop_recording()

    rec.stop()
    t.join(timeout=5.0)
    assert _frame_count(b) == 3
    assert _frame_count(c) == 4
    assert rec.recorded_count == 12


def test_unusable_encoder_still_produces_a_file(tmp_path):
    bus = ResultBus()
    rec = RecordWorker(bus=bus, subscribe_to='capture')
    t = threading.Thread(target=rec.run, daemon=True)
    t.start()
    out = str(tmp_path / 'fallback.mp4')
    t0 = time.perf_counter()
    rec.start_recording(out, 30, encoder='definitely_not_an_encoder')
    assert time.perf_counter() - t0 < 0.05            # no ffmpeg run in the caller's thread
    _publish(bus, 4)
    rec.stop_recording()
    rec.stop()
    t.join(timeout=5.0)
    assert rec.encoder == 'libx264'                    # resolved on the record thread
    assert os.path.exists(out) and _frame_count(out) == 4
