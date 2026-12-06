"""Tests for frame IDs, capture clocks, drop counting and latency probes (branch 1)."""
import csv
import os
import shutil
import threading
import time
import warnings

import cv2
import numpy as np
import pytest

from phonotaxis.resultbus import ResultBus, SharedBuffer, WorkerResult, ResultRingBuffer
from phonotaxis.timing import (CaptureClock, CaptureTimer, ClockMapper, FileClock,
                               LatencyProbes, now_ns, summarize_ms)
from phonotaxis.videosource import CV2VideoSource, FrameInfo, VideoSource
from phonotaxis.videoworkers import (CaptureWorker, FileCaptureWorker, ProcessWorker,
                                     RecordWorker, encoder_available, sidecar_path)


# ---------------------------------------------------------------------------
# ClockMapper / CaptureTimer
# ---------------------------------------------------------------------------

def _synthetic_clocks(n=2000, period_ns=4_761_905, offset_ns=5_000_000_000,
                      drift_ppm=0.0, min_delay_ns=300_000, seed=0):
    """hw timestamps and host arrival times with random positive transfer delay."""
    rng = np.random.default_rng(seed)
    hw = np.arange(n, dtype=np.int64) * period_ns + 1_000_000
    true_host = (hw * (1 + drift_ppm * 1e-6)).astype(np.int64) + offset_ns
    delay = min_delay_ns + rng.exponential(400_000, n).astype(np.int64)
    return hw, true_host, true_host + delay


def test_clock_mapper_recovers_offset_within_min_delay():
    hw, true_host, arrival = _synthetic_clocks()
    m = ClockMapper(window_ns=2_000_000_000)
    mapped = np.array([m.update(int(a), int(h)) for a, h in zip(arrival, hw)])
    err = mapped[200:] - true_host[200:]
    # mapped time = true host time + minimum transfer delay (constant bias, ~0.3 ms)
    assert np.all(err >= 300_000 - 1)
    assert np.all(err < 300_000 + 200_000)
    # far less jitter than the raw arrival times
    assert np.std(err) < 0.2 * np.std(arrival - true_host)


def test_clock_mapper_follows_drift():
    hw, true_host, arrival = _synthetic_clocks(n=6000, drift_ppm=100.0)
    m = ClockMapper(window_ns=2_000_000_000)
    mapped = np.array([m.update(int(a), int(h)) for a, h in zip(arrival, hw)])
    err = mapped[-500:] - true_host[-500:]
    # 100 ppm over a 2 s window is at most 0.2 ms of lag
    assert np.all(np.abs(err - 300_000) < 500_000)


def test_capture_timer_without_hw_uses_host_with_offset():
    timer = CaptureTimer(host_offset_ns=2_000_000)
    t, src = timer.stamp(10_000_000, None)
    assert src == CaptureClock.HOST and t == 8_000_000
    assert timer.invalid_hw_count == 0


def test_capture_timer_valid_hw_uses_camera():
    timer = CaptureTimer(host_offset_ns=0)
    hw, _, arrival = _synthetic_clocks(n=50)
    srcs = [timer.stamp(int(a), int(h), expect_hw=True)[1] for a, h in zip(arrival, hw)]
    assert all(s == CaptureClock.CAMERA for s in srcs)
    assert timer.invalid_hw_count == 0


@pytest.mark.parametrize('bad', ['zero', 'none', 'backwards', 'jump'])
def test_capture_timer_invalid_hw_falls_back_to_host(bad):
    timer = CaptureTimer(host_offset_ns=0)
    hw, _, arrival = _synthetic_clocks(n=20)
    hw = [int(h) for h in hw]
    if bad == 'zero':
        hw[10] = 0
    elif bad == 'none':
        hw[10] = None
    elif bad == 'backwards':
        hw[10] = hw[5]
    elif bad == 'jump':
        hw[10] = hw[9] + 5_000_000_000
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter('always')
        out = [timer.stamp(int(a), h, expect_hw=True) for a, h in zip(arrival, hw)]
    assert out[10][1] == CaptureClock.HOST
    assert out[10][0] == int(arrival[10])
    assert timer.invalid_hw_count >= 1
    assert sum(issubclass(x.category, RuntimeWarning) for x in w) == 1   # warned once
    # valid timestamps afterwards are used again
    assert out[-1][1] == CaptureClock.CAMERA


def test_capture_timer_always_zero_counts_every_frame_warns_once():
    timer = CaptureTimer(host_offset_ns=0)
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter('always')
        for i in range(10):
            t, src = timer.stamp(1000 + i, 0, expect_hw=True)
            assert src == CaptureClock.HOST
    assert timer.invalid_hw_count == 10
    assert len(w) == 1


def test_file_clock_is_deterministic():
    c = FileClock(fps=200.0, t0_ns=0)
    assert c.stamp(0) == (0, CaptureClock.FILE)
    assert c.stamp(200)[0] == 1_000_000_000


# ---------------------------------------------------------------------------
# Capture workers with fake sources
# ---------------------------------------------------------------------------

class FakeSource(VideoSource):
    """Synthetic camera: optionally reports hardware timestamps and frame ids."""

    def __init__(self, n=30, hw='valid', frame_ids=False, skip_ids=()):
        super().__init__()
        self.n = n
        self.hw = hw
        self.provides_hw_timestamps = hw is not None
        self.provides_frame_ids = frame_ids
        self.skip_ids = set(skip_ids)
        self.i = 0
        self.cam_id = 0

    def open(self):
        return True

    def release(self):
        pass

    @property
    def fps(self):
        return 200.0

    @property
    def frame_width(self):
        return 8

    @property
    def frame_height(self):
        return 8

    def read(self):
        raise AssertionError('CaptureWorker must use read_frame()')

    def read_frame(self):
        if self.i >= self.n:
            time.sleep(0.001)
            return FrameInfo(False, None, now_ns())
        time.sleep(0.0005)
        arrival = now_ns()
        img = np.full((8, 8), self.i % 255, dtype=np.uint8)
        hw = None
        if self.hw == 'valid':
            hw = 1_000_000 + self.i * 5_000_000
        elif self.hw == 'zero':
            hw = 0
        while self.cam_id in self.skip_ids:
            self.cam_id += 1
        cam_id = self.cam_id if self.provides_frame_ids else None
        self.cam_id += 1
        self.i += 1
        return FrameInfo(True, img, arrival, hw, cam_id)


def _run_capture(source, n_expected):
    bus = ResultBus()
    sub = bus.subscribe('capture', maxsize=1000)
    w = CaptureWorker(source, bus, host_offset_ms=0)
    t = threading.Thread(target=w.run, daemon=True)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        t.start()
        end = time.time() + 5
        while w.captured_count < n_expected and time.time() < end:
            time.sleep(0.005)
        w.stop()
        t.join(2)
    out = []
    while not sub.empty():
        out.append(sub.get_nowait())
    return w, out


@pytest.mark.parametrize('hw,expected', [(None, CaptureClock.HOST),
                                         ('valid', CaptureClock.CAMERA),
                                         ('zero', CaptureClock.HOST)])
def test_capture_worker_clock_source(hw, expected):
    w, msgs = _run_capture(FakeSource(n=20, hw=hw), 20)
    assert [m.frame_id for m in msgs] == list(range(20))
    assert all(m.meta['t_capture_source'] == int(expected) for m in msgs)
    t = [m.meta['t_capture_ns'] for m in msgs]
    assert all(b > a for a, b in zip(t, t[1:]))
    if hw == 'zero':
        assert w.clock.invalid_hw_count == 20


def test_capture_worker_counts_camera_drops():
    w, msgs = _run_capture(FakeSource(n=20, hw='valid', frame_ids=True, skip_ids={3, 4, 10}), 20)
    assert w.camera_drops.known and w.camera_drops.dropped == 3
    w2, _ = _run_capture(FakeSource(n=5, hw=None), 5)
    assert not w2.camera_drops.known


def test_frame_id_survives_two_chained_process_workers():
    bus = ResultBus()
    a = ProcessWorker(lambda m: {'x': 1}, SharedBuffer(capacity=100), name='a', bus=bus,
                      subscribe_to='capture', publish_to_bus=bus)
    out = SharedBuffer(capacity=100)
    b = ProcessWorker(lambda m: {'y': m.frame_id}, out, name='b', bus=bus, subscribe_to='a')
    threads = [threading.Thread(target=w.run, daemon=True) for w in (a, b)]
    for t in threads:
        t.start()
    for i in range(3):
        bus.publish(WorkerResult(time.time(), {'frame': None}, 'capture', frame_id=i,
                                 meta={'t_capture_ns': i}))
        time.sleep(0.02)
    time.sleep(0.1)
    a.stop(); b.stop()
    for t in threads:
        t.join(1)
    got = []
    while (r := out.try_read_result()) is not None:
        got.append(r)
    assert [r.frame_id for r in got] == [0, 1, 2]
    assert [r.data['y'] for r in got] == [0, 1, 2]
    assert [r.meta['t_capture_ns'] for r in got] == [0, 1, 2]


def test_ring_buffer_counts_overwrites():
    q = ResultRingBuffer(capacity=3)
    for i in range(5):
        q.put_nowait(WorkerResult(0.0, {}, 'x', frame_id=i))
    assert q.dropped == 2
    assert [q.get_nowait().frame_id for _ in range(3)] == [2, 3, 4]


def test_file_capture_worker_uses_file_clock(tmp_path):
    path = str(tmp_path / 'v.avi')
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*'MJPG'), 50, (32, 32), False)
    for i in range(10):
        writer.write(np.full((32, 32), i * 20, dtype=np.uint8))
    writer.release()
    bus = ResultBus()
    sub = bus.subscribe('capture', maxsize=100)
    w = FileCaptureWorker(CV2VideoSource(path), bus, fps_limit=1000)
    w.run()
    msgs = []
    while not sub.empty():
        msgs.append(sub.get_nowait())
    assert [m.frame_id for m in msgs] == list(range(10))
    assert [m.meta['source_index'] for m in msgs] == list(range(10))
    assert all(m.meta['t_capture_source'] == int(CaptureClock.FILE) for m in msgs)
    dt = np.diff([m.meta['t_capture_ns'] for m in msgs])
    assert np.all(np.abs(dt - 20_000_000) <= 1)   # exactly 1/50 s, regardless of fps_limit


# ---------------------------------------------------------------------------
# Recorder sidecar and drops
# ---------------------------------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(
    shutil.which('ffmpeg') is None or not encoder_available('libx264'),
    reason='ffmpeg with libx264 is required')


@needs_ffmpeg
def test_recorder_sidecar_and_drop_count(tmp_path):
    bus = ResultBus()
    rec = RecordWorker(bus=bus, subscribe_to='capture')
    t = threading.Thread(target=rec.run, daemon=True)
    t.start()
    out = str(tmp_path / 'a.mp4')
    rec.start_recording(out, 30, encoder='libx264')
    ids = [0, 1, 2, 5, 6, 9]          # 3,4,7,8 "lost" upstream
    for fid in ids:
        bus.publish(WorkerResult(time.time(), {'frame': np.zeros((64, 64), np.uint8)}, 'capture',
                                 frame_id=fid, meta={'t_capture_ns': 1000 + fid,
                                                     't_capture_source': 1,
                                                     't_arrival_ns': 2000 + fid}))
        time.sleep(0.002)
    rec.stop_recording()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        rec.stop()
        t.join(5)
    with open(sidecar_path(out)) as f:
        rows = list(csv.DictReader(f))
    assert [int(r['frame_id']) for r in rows] == ids
    assert [int(r['t_capture_ns']) for r in rows] == [1000 + i for i in ids]
    assert rows[0]['hw_timestamp_ns'] == '' and rows[0]['t_capture_source'] == '1'
    assert rec.dropped_count == 4
    assert rec.finished_files == [(out, 6, 4)]


# ---------------------------------------------------------------------------
# Latency probes
# ---------------------------------------------------------------------------

def test_probes_disabled_record_nothing():
    p = LatencyProbes(capacity=10)
    p.stamp('a', 1)
    assert p.snapshot() == {}


def test_probes_hops_and_context():
    p = LatencyProbes(capacity=100)
    p.enable()
    for f in range(5):
        p.stamp('a', f, t_ns=f * 10_000_000)
        p.set_context(f)
        p.stamp('b', t_ns=f * 10_000_000 + 2_000_000)   # frame from context
    hops = p.hops(['a', 'b'])
    assert np.allclose(hops['a->b'], 2.0)
    assert summarize_ms(hops['a->b'])['p99'] == pytest.approx(2.0)


def test_probes_wraparound_keeps_latest():
    p = LatencyProbes(capacity=4)
    p.enable()
    for f in range(10):
        p.stamp('a', f, t_ns=f)
    assert p.overflowed
    assert sorted(p.snapshot()['a']) == [6, 7, 8, 9]


def test_probes_timestamp_map():
    p = LatencyProbes()
    p.enable()
    p.register_timestamp(1.5, 7)
    assert p.frame_for_timestamp(1.5) == 7
    assert p.frame_for_timestamp(2.5) is None


# ---------------------------------------------------------------------------
# VideoThread end to end: frame ids saved in /videoTracking
# ---------------------------------------------------------------------------

def test_video_thread_saves_frame_ids_and_capture_clock(tmp_path):
    h5py = pytest.importorskip('h5py')
    from phonotaxis.videomodule import VideoThread
    path = str(tmp_path / 'v.avi')
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*'MJPG'), 30, (100, 100), False)
    for i in range(10):
        frame = np.full((100, 100), 255, np.uint8)
        cv2.circle(frame, (50 + 2 * i, 50), 5, 0, -1)
        writer.write(frame)
    writer.release()

    vt = VideoThread(camera_index=path, tracking=True, fps_limit=30, loop=False)
    vt.set_minarea(10)
    vt.start()
    assert vt.wait(3000)
    assert vt.frame_ids == list(range(10))
    drops = vt.drop_counts()
    assert drops['camera'] is None and drops['recorder'] == 0

    with h5py.File(str(tmp_path / 's.h5'), 'w') as f:
        vt.append_to_file(f)
        g = f['videoTracking']
        assert list(g['frame_id'][:]) == list(range(10))
        assert np.all(g['t_capture_source'][:] == int(CaptureClock.FILE))
        assert np.all(np.diff(g['t_capture_ns'][:]) > 0)
        assert len(g['timestamps']) == 10
