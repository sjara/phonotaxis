"""
Tracking slower than the camera: the main chain processes every k-th frame
(set_tracking_fps), while recorders still get every captured frame.
"""
import csv
import os
import time

import pytest

from phonotaxis.pipeline import FrameLog, MainChain
from phonotaxis.resultbus import ResultBus, WorkerResult
from phonotaxis.simsources import SimulatedCamera
from phonotaxis.timing import now_ns
from phonotaxis.videomodule import VideoThread
from phonotaxis.videoworkers import CropTransform, encoder_available

import numpy as np


def _publish(bus, i):
    bus.publish(WorkerResult(time.time(), {'frame': np.zeros((4, 4), np.uint8)}, 'capture', frame_id=i,
                             meta={'t_capture_ns': now_ns(), 't_capture_source': 1, 't_arrival_ns': now_ns()}))


def test_replay_chain_processes_only_the_grid():
    bus = ResultBus()
    sub = bus.subscribe('capture', maxsize=100)
    chain = MainChain(sub, mode='replay', frame_log=FrameLog(), process_every=3)
    for i in range(20):
        _publish(bus, i)
    processed = []
    while not sub.empty():
        msg = chain._next_frame()
        if msg is not None:
            processed.append(msg.frame_id)
    assert processed == [0, 3, 6, 9, 12, 15, 18]
    assert chain.decimated == 13 and chain.skipped == 0


def test_live_chain_takes_the_newest_grid_frame_and_counts_separately():
    bus = ResultBus()
    sub = bus.subscribe('capture', maxsize=100)
    chain = MainChain(sub, process_every=4)
    for i in range(10):                     # 0, 4, 8 on the grid; the chain was late
        _publish(bus, i)
    msg = chain._next_frame()
    assert msg.frame_id == 8
    assert chain.skipped == 2               # 0 and 4: lost because the chain fell behind
    assert chain.decimated == 7             # off the grid: left out on purpose


def test_budget_is_per_processed_frame():
    chain = MainChain(ResultBus().subscribe('capture'), fps=200, process_every=4)
    assert chain.budget_ns == pytest.approx(0.7 * 4 / 200 * 1e9)


def test_tracking_step_from_the_camera_rate_with_hysteresis():
    vt = VideoThread(SimulatedCamera(fps=210), tracking_fps=60)
    vt.fps = 210.0
    vt._apply_tracking_rate()
    assert vt.process_every == 4 and vt.tracking_fps == pytest.approx(52.5)
    vt.fps = 209.9                          # 209.9 / 60 = 3.498: would round to 3
    vt._apply_tracking_rate()
    assert vt.process_every == 4
    vt.fps = 120.0                          # a real change of camera rate
    vt._apply_tracking_rate()
    assert vt.process_every == 2
    vt.fps = 210.0
    vt.set_tracking_fps(70)                 # explicit: no hysteresis
    assert vt.process_every == 3
    vt.set_tracking_fps(None)
    assert vt.process_every == 1


needs_ffmpeg = pytest.mark.skipif(not encoder_available('libx264'), reason='needs ffmpeg with libx264')


@needs_ffmpeg
def test_tracking_at_a_fraction_while_the_crop_records_every_frame(qtbot, tmp_path):
    cam = SimulatedCamera(fps=200, size=(960, 720), motion='circle', period_s=2.0)
    vt = VideoThread(cam, tracking=True, tracking_fps=50)
    crop = vt.add_recorder('crop', transform=CropTransform(480, vt.tracker_center))
    vt.start()
    try:
        qtbot.waitUntil(lambda: len(vt.frame_log) > 10, timeout=4000)
        path = str(tmp_path / 'crop.mp4')
        crop.start_recording(path, fps=vt.fps, encoder='libx264')
        qtbot.wait(1500)
        crop.stop_recording()
        qtbot.wait(800)
    finally:
        vt.stop()
        vt.wait(3000)
    assert vt.process_every == 4
    ids = vt.frame_log.array('frame_id')
    assert (ids % 4 == 0).all()
    assert vt.chain.skipped <= 2 and vt.chain.decimated > 3 * len(ids) - 10
    with open(os.path.splitext(path)[0] + '.frames.csv', newline='') as f:
        rows = list(csv.DictReader(f))
    fids = np.array([int(r['frame_id']) for r in rows])
    assert len(fids) > 250 and (np.diff(fids) == 1).all()       # every camera frame
    assert {(int(r['crop_w']), int(r['crop_h'])) for r in rows} == {(480, 480)}
    # the crop follows the animal (the box moves) with the newest tracked centroid
    xs = {int(r['crop_x']) for r in rows}
    assert len(xs) > 10
    centre_ids = np.array([int(r['crop_center_frame_id']) for r in rows])
    assert (centre_ids[centre_ids >= 0] % 4 == 0).all()
    known = centre_ids >= 0
    assert (fids[known] - centre_ids[known] >= 0).all()           # never a later frame's centroid


def test_latest_history_gives_the_value_of_a_frame_or_earlier():
    from phonotaxis.latest import LatestHistory
    h = LatestHistory(maxlen=5)
    assert h.at(3) is None
    for fid in (0, 3, 6, 9, 12, 15):
        h.write((fid, fid), fid)
    assert h.read().frame_id == 15
    assert h.at(7).frame_id == 6 and h.at(9).frame_id == 9 and h.at(100).frame_id == 15
    assert h.at(1).frame_id == 3                     # 0 fell out of the history: the oldest kept
    assert h.at(None).frame_id == 15


def test_a_late_recorder_crops_around_the_centroid_of_its_frame():
    from phonotaxis.latest import LatestHistory
    centers = LatestHistory()
    for fid in range(0, 100, 4):                     # tracked every 4th frame, moving right
        centers.write((100.0 + 10 * fid, 240.0), fid)
    crop = CropTransform(100, centers)
    img = np.zeros((480, 2000), np.uint8)
    msg = WorkerResult(0.0, {}, 'capture', frame_id=42)   # the recorder is 55 frames behind
    _, (x0, y0, w, h, cfid) = crop(img, msg)
    assert cfid == 40 and x0 == int(round(100 + 10 * 40 - 50))
