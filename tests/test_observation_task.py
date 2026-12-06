"""Tests for Observation, Kinematics, detectors, ControlMapper, TaskLogic and recorders (branch 3)."""
import csv
import math
import shutil
import threading
import time

import cv2
import h5py
import numpy as np
import pytest

from phonotaxis.detectors import (ControlMapper, EdgeDetector, ThresholdDetector, ZoneDetector,
                                  point_in_zone, wrap_angle)
from phonotaxis.kinematics import Kinematics
from phonotaxis.latest import LatestValue
from phonotaxis.pipeline import Event, EventSink, Frame, FramePacket, Observation, TaskOutput, Topic
from phonotaxis.resultbus import ResultBus, WorkerResult
from phonotaxis.task import TaskLogic, run_task
from phonotaxis.videoworkers import CropTransform, EveryNth, RecordWorker, encoder_available

MS = 1_000_000


def obs(i, t_ms, x=-1.0, y=-1.0, **kw):
    valid = kw.pop('valid', x >= 0 and y >= 0)
    return Observation(i, int(t_ms * MS), 0, x, y, valid=valid, **kw)


# ---------------------------------------------------------------------------
# Kinematics: dt from capture time
# ---------------------------------------------------------------------------

def run_kin(times_s, xs, frame_ids=None, dt_mode='timestamp', fps=None, window=1):
    k = Kinematics(smoothing_window=window, dt_mode=dt_mode, fps=fps)
    out = []
    for n, (t, x) in enumerate(zip(times_s, xs)):
        fid = n if frame_ids is None else frame_ids[n]
        out.append(k.observe(fid, int(round(t * 1e9)), x, 50.0))
    return out


def test_kinematics_constant_rate():
    t = np.arange(50) / 210.0
    o = run_kin(t, 10 + 100 * t)                # 100 px/s
    assert o[0].velocity == 0 and math.isnan(o[0].dt)
    assert all(v.velocity == pytest.approx(100, rel=1e-6) for v in o[1:])
    assert all(v.dt == pytest.approx(1 / 210, rel=1e-6) for v in o[1:])
    assert o[5].heading == pytest.approx(0.0)


def test_kinematics_jittered_host_clock_uses_measured_interval():
    rng = np.random.default_rng(0)
    t = np.cumsum(rng.uniform(0.6, 1.4, 200) / 210.0)   # fluctuating interval
    o = run_kin(t, 10 + 100 * t)
    assert all(v.velocity == pytest.approx(100, rel=1e-6) for v in o[1:])
    # 'nominal' assumes a fixed interval and is wrong here (why it is not the default)
    n = run_kin(t, 10 + 100 * t, dt_mode='nominal', fps=210.0)
    err = np.array([abs(v.velocity - 100) for v in n[1:]])
    assert err.max() > 20


def test_kinematics_dropped_frame_and_untracked_frame():
    t = np.arange(20) / 210.0
    keep = [i for i in range(20) if i != 7]          # frame 7 dropped
    o = run_kin(t[keep], 10 + 100 * t[keep], frame_ids=keep)
    assert all(v.velocity == pytest.approx(100, rel=1e-6) for v in o[1:])
    assert o[7].dt == pytest.approx(2 / 210, rel=1e-6)
    # nominal mode uses the frame_id gap: also correct at a fixed rate
    n = run_kin(t[keep], 10 + 100 * t[keep], frame_ids=keep, dt_mode='nominal', fps=210.0)
    assert all(v.velocity == pytest.approx(100, rel=1e-6) for v in n[1:])
    # an untracked frame in between: velocity over the time since the last tracked sample
    xs = list(10 + 100 * t)
    xs[10] = -1
    u = run_kin(t, xs)
    assert not u[10].valid and u[10].velocity == 0 and u[10].x == -1
    assert u[11].velocity == pytest.approx(100, rel=1e-6)
    assert u[11].dt == pytest.approx(2 / 210, rel=1e-6)


def test_kinematics_smoothing_converges_and_reset():
    t = np.arange(60) / 210.0
    o = run_kin(t, 10 + 100 * t, window=10)
    assert o[-1].velocity == pytest.approx(100, rel=1e-6)
    k = Kinematics(smoothing_window=3)
    k.observe(0, 0, 10, 10)
    k.observe(1, 10 * MS, 11, 10)
    k.update(reset=True)
    assert k.observe(2, 20 * MS, 50, 10).velocity == 0      # no history after reset
    with pytest.raises(ValueError):
        Kinematics(dt_mode='bogus')


def test_kinematics_angular_velocity_wraps_axially():
    k = Kinematics(smoothing_window=1)
    k.observe(0, 0, 10, 10, orientation=math.pi / 2 - 0.05)
    o = k.observe(1, 10 * MS, 11, 10, orientation=-math.pi / 2 + 0.05)   # same axis, 0.1 rad apart
    assert o.angular_velocity == pytest.approx(0.1 / 0.01, rel=1e-6)


def test_kinematics_inline_reads_tracker_output():
    k = Kinematics(smoothing_window=1)
    f0 = Frame(0, None, 0, 0, 0, 0.0)
    f1 = Frame(1, None, 10 * MS, 0, 0, 0.0)
    p0 = FramePacket(f0, results={'contour_tracker': {'points': ((10, 20),), 'orientations': (0.3,), 'area': 50.0}})
    p1 = FramePacket(f1, results={'contour_tracker': {'points': ((12, 20),), 'orientations': (0.3,), 'area': 50.0}})
    k.step(p0)
    o = k.step(p1)
    assert o.valid and o.velocity == pytest.approx(200) and o.area == 50.0 and o.t_capture_source == 0
    assert o.wall_time == 0.0
    assert k.log_fields(o)['velocity'] == pytest.approx(200)


# ---------------------------------------------------------------------------
# Detectors
# ---------------------------------------------------------------------------

def test_zone_detector_catches_one_frame_visit():
    z = ZoneDetector({'IZ': ('circular', (50, 50, 10))})
    ev = []
    for i, x in enumerate([10, 50, 10, 10]):
        ev += z.process(obs(i, i * 5, x, 50))
    assert [(e.name, e.frame_id) for e in ev] == [('IZin', 1), ('IZout', 2)]
    assert ev[0].t_capture_ns == 5 * MS and ev[0].source == 'zones'
    assert z.declare_events() == ['IZin', 'IZout']


def test_zone_untracked_counts_as_outside_and_rectangles():
    z = ZoneDetector({'R': ('rectangular', (0, 0, 20, 20))})
    names = [e.name for i, x in enumerate([5, -1, 5]) for e in z.process(obs(i, i, x, 5))]
    assert names == ['Rin', 'Rout', 'Rin']
    assert point_in_zone(20, 20, 'rectangular', (0, 0, 20, 20))
    with pytest.raises(ValueError):
        ZoneDetector({'bad': ('circular', (1, 2))})


def test_dwell_time_in_capture_time():
    e = EdgeDetector('Z', min_dwell_s=0.020)
    seq = [False, True, True, False, True, True, True, True, True]   # 5 ms per frame
    out = [(i, e.update(v, i, i * 5 * MS)) for i, v in enumerate(seq)]
    events = [(i, ev) for i, ev in out if ev is not None]
    # the 10 ms visit (frames 1-2) is too short; the visit from frame 4 completes 20 ms at frame 8
    assert len(events) == 1
    i, ev = events[0]
    assert i == 8 and ev.name == 'Zin' and ev.t_onset_ns == 20 * MS and ev.t_capture_ns == 40 * MS


def test_rearm_reemits_in():
    z = ZoneDetector({'IZ': ('circular', (50, 50, 10))})
    assert [e.name for e in z.process(obs(0, 0, 50, 50))] == ['IZin']
    assert z.process(obs(1, 5, 50, 50)) == []
    z.update(rearm=True)
    assert [e.name for e in z.process(obs(2, 10, 50, 50))] == ['IZin']


def test_threshold_detector_hysteresis():
    d = ThresholdDetector('fast', {'velocity': (100, None)}, hysteresis={'velocity': 20})
    vs = [50, 105, 90, 85, 79, 95, 101]
    names = []
    for i, v in enumerate(vs):
        names += [(i, e.name) for e in d.process(obs(i, i, 10, 10, velocity=v))]
    # on at 105; stays on down to 80; off at 79; on again only at >= 100
    assert names == [(1, 'fastin'), (4, 'fastout'), (6, 'fastin')]


def test_threshold_detector_band_and_invalid():
    d = ThresholdDetector('cont', {'velocity': (100, None), 'angular_velocity': (2, 10)})
    assert d.process(obs(0, 0, 10, 10, velocity=150, angular_velocity=5))[0].name == 'contin'
    assert d.process(obs(1, 1, 10, 10, velocity=150, angular_velocity=11))[0].name == 'contout'
    d.process(obs(2, 2, 10, 10, velocity=150, angular_velocity=5))
    assert d.active
    assert d.process(obs(3, 3, valid=False, velocity=150, angular_velocity=5))[0].name == 'contout'


def test_control_mapper_linear_table_and_target():
    lv = LatestValue()
    m = ControlMapper('gain', 'x', in_range=(0, 100), out_range=(0, 1), output=lv)
    assert m.process(obs(3, 7, 50, 0)) == {'gain': 0.5}
    item = lv.read()
    assert item.frame_id == 3 and item.t_capture_ns == 7 * MS
    assert m.process(obs(4, 8, 150, 0)) == {'gain': 1.0}            # clipped
    assert m.process(obs(5, 9, valid=False)) is None and lv.read().frame_id == 4

    t = ControlMapper('gain', 'velocity', mapping='table', table=[(0, 0), (100, 1), (200, 0.5)])
    assert t.process(obs(0, 0, 1, 1, velocity=150))['gain'] == pytest.approx(0.75)

    b = ControlMapper('azimuth', 'target_bearing', in_range=(-math.pi, math.pi), out_range=(-90, 90))
    assert b.process(obs(0, 0, 10, 10)) is None                     # no target yet
    b.update(target=(10, 50))                                       # straight "down" in image coords
    out = b.process(obs(1, 1, 10, 10, heading=0.0))
    assert out['azimuth'] == pytest.approx(45.0)                    # +π/2 -> +45
    assert wrap_angle(3 * math.pi) == pytest.approx(-math.pi)


# ---------------------------------------------------------------------------
# Task logic
# ---------------------------------------------------------------------------

class PointsTask(TaskLogic):
    """Points grow while fast, shrink otherwise; 'Goalin' once when >= goal."""
    name = 'points'

    def __init__(self, goal=10.0):
        super().__init__()
        self.goal = goal
        self.fast = ThresholdDetector('fast', {'velocity': (100, None)})
        self.on_reset()

    def declare_events(self):
        return ['Goalin', 'Goalout']

    def on_reset(self, trial=None):
        self.points = 0.0
        self.prev_t = None
        self.reached = False
        self.trial = trial

    def step(self, o):
        self.fast.process(o)
        dt = 0.0 if self.prev_t is None else o.t_capture_s - self.prev_t
        self.prev_t = o.t_capture_s
        self.points = self.points + 100 * dt if self.fast.active else max(0.0, self.points - 50 * dt)
        events = []
        if self.points >= self.goal and not self.reached:
            self.reached = True
            events.append(Event('Goalin', o.frame_id, o.t_capture_ns, self.name))
        return TaskOutput(o.frame_id, o.t_capture_ns, events, vars={'points': self.points})


def _seq(n=100):
    return [obs(i, i * 10, 10 + i, 10, velocity=150 if (i // 20) % 2 == 0 else 20) for i in range(n)]


def test_task_points_use_capture_time_and_single_goal_edge():
    out = run_task(PointsTask(goal=10.0), _seq())
    pts = [o.vars['points'] for o in out]
    assert pts[1] == pytest.approx(1.0)              # 100 pts/s x 10 ms
    goals = [(o.frame_id, e.name) for o in out for e in o.events]
    assert goals == [(10, 'Goalin')]                 # exactly once (latch in the task, not the GUI)


def test_task_outputs_independent_of_batching():
    seq = _seq()
    ref = run_task(PointsTask(), seq)
    t = PointsTask()
    out, i = [], 0
    for size in (1, 7, 3, 50, 39):
        out += t.step_batch(seq[i:i + size])
        i += size
    assert [(o.frame_id, o.vars, [e.name for e in o.events]) for o in out] == \
           [(o.frame_id, o.vars, [e.name for e in o.events]) for o in ref]


def test_task_commands_apply_at_frame_boundary_and_are_logged():
    t = PointsTask()
    seq = _seq(30)
    t.step_batch(seq[:15])
    t.command('reset', trial=1)
    out = t.step_batch(seq[15:])
    assert out[0].vars['points'] == 0.0 and t.trial == 1
    assert t.command_log == [(15, 'reset', {'trial': 1})]
    with pytest.raises(ValueError):
        t.command('nonexistent')


def test_event_sink_logs_and_isolates_listener_errors(tmp_path):
    sink = EventSink()
    got = []
    sink.add_listener(got.append)
    sink.add_listener(lambda e: 1 / 0)
    with pytest.warns(RuntimeWarning):
        sink.emit([Event('Ain', 1, 5), Event('Aout', 2, 6)])
    assert [e.name for e in got] == ['Ain', 'Aout'] and [e.name for e in sink.events()] == ['Ain', 'Aout']
    with h5py.File(str(tmp_path / 'e.h5'), 'w') as f:
        sink.save(f.create_group('events'))
        assert f['events/frame_id'][:].tolist() == [1, 2]


def test_topic_callback_subscription():
    t = Topic('x')
    got = []
    t.subscribe_callback(got.append)
    t.publish(1)
    t.publish(2)
    assert got == [1, 2]


# ---------------------------------------------------------------------------
# Through VideoThread (replay of a synthetic recording)
# ---------------------------------------------------------------------------

def _make_recording(tmp_path, n=60):
    path = str(tmp_path / 'rec.avi')
    w = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*'MJPG'), 30, (160, 100), False)
    for i in range(n):
        f = np.full((100, 160), 255, np.uint8)
        cv2.circle(f, (20 + 2 * i, 50), 8, 0, -1)
        w.write(f)
    w.release()
    with open(str(tmp_path / 'rec.frames.csv'), 'w', newline='') as f:
        wr = csv.writer(f)
        wr.writerow(['frame_id', 'camera_frame_id', 't_capture_ns', 't_capture_source',
                     't_arrival_ns', 'hw_timestamp_ns', 'wall_time'])
        for k in range(n):
            wr.writerow([k, '', 5_000_000_000 + k * 10 * MS, 0, '', '', 1700000000.0 + k / 100])
    return path


class FakeStateMachine:
    def __init__(self):
        from PyQt6.QtCore import QObject, pyqtSignal

        class _S(QObject):
            stateChanged = pyqtSignal(int)
        self._s = _S()
        self.stateChanged = self._s.stateChanged
        self.is_active = False
        self.inputs = []

    def start(self):
        self.is_active = True
        self.stateChanged.emit(0)

    def process_input(self, i):
        self.inputs.append(i)


def _replay(path, setup):
    from phonotaxis.videomodule import VideoThread
    from phonotaxis.videosource import ReplaySource
    vt = VideoThread(ReplaySource(path), tracking=True, replay=True, display_fps=100)
    vt.set_threshold(128)
    vt.set_minarea(10)
    vt.set_kinematics(smoothing_window=1)
    setup(vt)
    vt.start()
    vt.wait()
    return vt


def test_videothread_zones_task_and_saved_logs(qtbot, tmp_path):
    from phonotaxis.videomodule import EventRouter, VideoInterface
    path = _make_recording(tmp_path)
    sm = FakeStateMachine()
    holder = {}

    def setup(vt):
        vi = VideoInterface(vt, zones={'Z': ('rectangular', (60, 0, 90, 100))})
        router = EventRouter(vt, inputs=['Goal'], event_offset=len(vi.get_events()))
        vi.connect_state_machine(sm)
        router.connect_state_machine(sm)
        sm.start()
        vt.add_task(PointsTask(goal=10.0))
        holder.update(vi=vi, router=router)

    vt = _replay(path, setup)
    qtbot.waitUntil(lambda: len(sm.inputs) >= 3, timeout=3000)   # queued signals delivered
    log = vt.frame_log.arrays()
    # centroid x = 20 + 2k: inside [60, 90] for k = 20..35
    names = [(e.name, e.frame_id) for e in vt.events.events()]
    assert ('Zin', 20) in names and ('Zout', 36) in names
    assert ('Goalin', 10) in names       # fast from frame 1: 100 points/s x 10 ms per frame
    assert sorted(sm.inputs) == [0, 1, 2]
    assert np.allclose(log['kinematics.velocity'][1:], 200.0)
    tlog = vt.tasks['points']['log'].arrays()
    assert tlog['frame_id'].tolist() == list(range(60))           # every observation
    assert vt.task_output('points').frame_id == 59
    with h5py.File(str(tmp_path / 'out.h5'), 'w') as f:
        vt.append_to_file(f)
        assert f['videoTracking'].attrs['kinematics_dt_mode'] == 'timestamp'
        assert list(f['videoTracking/events/name'].asstr()[:]).count('Zin') == 1
        assert len(f['videoTracking/tasks/points/points'][:]) == 60
        assert 'commands' in f['videoTracking/tasks/points']


def test_videointerface_inactive_state_machine_drops_and_rearms(qtbot, tmp_path):
    from phonotaxis.videomodule import VideoInterface
    path = _make_recording(tmp_path, n=30)
    sm = FakeStateMachine()

    def setup(vt):
        vi = VideoInterface(vt, zones={'Z': ('rectangular', (0, 0, 200, 100))})   # always inside
        vi.connect_state_machine(sm)     # never started
    vt = _replay(path, setup)
    qtbot.wait(50)
    assert [e.name for e in vt.events.events()] == ['Zin']
    assert sm.inputs == []


def test_videointerface_without_thread_uses_points(qtbot):
    from phonotaxis.videomodule import VideoInterface
    vi = VideoInterface(zones={'Z': ('circular', (50, 50, 10))})
    sm = FakeStateMachine()
    vi.connect_state_machine(sm)
    sm.start()
    for p in [(10, 10), (50, 50), (52, 50), (10, 10)]:
        vi.on_frame_processed(time.time(), None, (p,))
    assert sm.inputs == [0, 1]
    assert vi.previous_zone_states == {'Z': False}


# ---------------------------------------------------------------------------
# Recorders: select / transform
# ---------------------------------------------------------------------------

def test_every_nth_count_between():
    s = EveryNth(7)
    for a in range(0, 30):
        for b in range(a + 1, 45):
            assert s.count_between(a, b) == sum(1 for f in range(a + 1, b) if s(f)), (a, b)
    assert EveryNth(7, offset=3)(10)


def test_crop_transform_box_and_padding():
    lv = LatestValue()
    img = np.arange(100 * 200, dtype=np.uint32).reshape(100, 200).astype(np.uint8)
    c = CropTransform(40, lv)
    msg = WorkerResult(0.0, {}, 'capture', frame_id=0)
    out, extra = c(img, msg)
    assert out.shape == (40, 40) and extra == (80, 30, 40, 40, -1)     # image center
    lv.write((5, 95), frame_id=12)
    out, extra = c(img, WorkerResult(0.0, {}, 'capture', frame_id=1))
    assert extra == (0, 60, 40, 40, 12)                                 # clamped inside
    assert np.array_equal(out, img[60:100, 0:40])
    big = CropTransform((300, 50), lv)
    out, extra = big(img, msg)
    assert out.shape == (50, 300) and np.all(out[:, 200:] == 0)        # zero-padded
    slow = CropTransform(40, lv, update_every=7)
    slow(img, WorkerResult(0.0, {}, 'capture', frame_id=0))
    lv.write((150, 50), frame_id=13)
    assert slow(img, WorkerResult(0.0, {}, 'capture', frame_id=3))[1][4] == 12   # not moved yet
    assert slow(img, WorkerResult(0.0, {}, 'capture', frame_id=7))[1][4] == 13


needs_ffmpeg = pytest.mark.skipif(shutil.which('ffmpeg') is None or not encoder_available('libx264'),
                                  reason='ffmpeg with libx264 is required')


def _record(tmp_path, ids, **kw):
    bus = ResultBus()
    rec = RecordWorker(bus=bus, subscribe_to='capture', **kw)
    t = threading.Thread(target=rec.run, daemon=True)
    t.start()
    path = str(tmp_path / 'r.mp4')
    rec.start_recording(path, 30, encoder='libx264')
    for fid in ids:
        img = np.full((64, 80), fid % 256, np.uint8)
        bus.publish(WorkerResult(time.time(), {'frame': img}, 'capture', frame_id=fid,
                                 meta={'t_capture_ns': fid * 1000}))
        time.sleep(0.001)
    time.sleep(0.1)
    rec.stop_recording()
    time.sleep(0.2)
    rec.stop()
    t.join(3)
    with open(path[:-4] + '.frames.csv', newline='') as f:
        rows = list(csv.DictReader(f))
    return rec, rows


@needs_ffmpeg
def test_30fps_selection_stays_aligned_after_drops(tmp_path):
    ids = [i for i in range(100) if i not in (14, 15, 30, 31, 32, 33, 34, 35, 36, 40)]
    rec, rows = _record(tmp_path, ids, select=EveryNth(7))
    written = [int(r['frame_id']) for r in rows]
    assert written == [i for i in ids if i % 7 == 0]
    assert rec.dropped_count == 2                     # frames 14 and 35 were selected but lost


@needs_ffmpeg
def test_crop_recorder_writes_every_frame_with_crop_box(tmp_path):
    lv = LatestValue()
    lv.write((10, 10), frame_id=3)
    rec, rows = _record(tmp_path, list(range(20)), transform=CropTransform(32, lv))
    assert [int(r['frame_id']) for r in rows] == list(range(20))
    assert rows[0]['crop_x'] == '0' and rows[0]['crop_w'] == '32' and rows[0]['crop_center_frame_id'] == '3'
    cap = cv2.VideoCapture(str(tmp_path / 'r.mp4'))
    ok, f = cap.read()
    assert ok and f.shape[:2] == (32, 32)
    assert rec.dropped_count == 0
