"""Tests for modules, connections, the main chain, the frame log and replay (branch 2)."""
import csv
import os
import threading
import time
import tracemalloc
import warnings

import cv2
import numpy as np
import pytest

from phonotaxis.pipeline import (AsyncLatest, AsyncLossless, ForkJoin, Frame, FrameLog,
                                 FunctionModule, LatestSubscription, LosslessSubscription,
                                 MainChain, Module, Topic, merge_plan_from_log)
from phonotaxis.resultbus import ResultBus, WorkerResult
from phonotaxis.timing import CaptureClock, now_ns


def make_frame(i, img=None, t=None):
    return Frame(frame_id=i, image=img if img is not None else np.zeros((4, 4), np.uint8),
                 t_capture_ns=now_ns() if t is None else t, t_capture_source=1,
                 t_arrival_ns=now_ns(), wall_time=time.time())


def wait_until(cond, timeout=3.0):
    end = time.time() + timeout
    while not cond() and time.time() < end:
        time.sleep(0.002)
    return cond()


class Record(Module):
    def __init__(self, name, sleep=0.0):
        self.name = name
        self.sleep = sleep
        self.seen = []
        self.batches = []

    def step(self, x):
        if self.sleep:
            time.sleep(self.sleep)
        self.seen.append(getattr(x, 'frame_id', x))
        return {'n': len(self.seen)}

    def step_batch(self, xs):
        self.batches.append(len(xs))
        if self.sleep:
            time.sleep(self.sleep)
        self.seen.extend(getattr(x, 'frame_id', x) for x in xs)
        return [{'frame_id': x.frame_id} for x in xs]

    def log_fields(self, out):
        return {'n': out['n']}


# ---------------------------------------------------------------------------
# Subscriptions
# ---------------------------------------------------------------------------

def test_latest_subscription_keeps_newest_and_counts_skips():
    s = LatestSubscription()
    for i in range(5):
        s.put(i)
    assert s.take(0) == 4 and s.skipped == 4
    assert s.take(0) is None


def test_lossless_subscription_order_and_overflow_warning():
    s = LosslessSubscription(capacity=3, name='q')
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter('always')
        for i in range(5):
            s.put(i)
    assert s.take_all(0) == [0, 1, 2]
    assert s.overflow == 2 and len(w) == 1


# ---------------------------------------------------------------------------
# Async connections
# ---------------------------------------------------------------------------

def test_async_latest_never_blocks_and_tags_frames():
    src = Topic('src')
    mod = Record('slow', sleep=0.02)
    conn = AsyncLatest(mod, src)
    conn.start()
    t0 = time.perf_counter()
    for i in range(50):
        src.publish(make_frame(i))
        time.sleep(0.001)
    publish_time = time.perf_counter() - t0
    assert publish_time < 0.5                      # producer never waited for the 20 ms module
    assert wait_until(lambda: conn.idle)
    conn.stop()
    assert conn.skipped > 20 and mod.seen[-1] == 49
    item = conn.value.read()
    assert item.frame_id == 49 and item.age_ns() > 0


def test_async_lossless_processes_everything_in_order_in_batches():
    src = Topic('src')
    mod = Record('slow', sleep=0.01)
    conn = AsyncLossless(mod, src)
    out = conn.output.subscribe_lossless()
    conn.start()
    for i in range(200):
        src.publish(make_frame(i))
        time.sleep(0.0005)
    assert wait_until(lambda: conn.idle)
    conn.stop()
    assert mod.seen == list(range(200))
    assert max(mod.batches) > 1                    # caught up by batching
    assert [o.frame_id for o in out.take_all(0)] == list(range(200))
    assert conn.processed == 200 and conn.overflow == 0
    assert conn.max_lag_ns > 0


def test_async_errors_are_counted_not_fatal():
    src = Topic('src')

    def boom(x):
        if x.frame_id == 1:
            raise ValueError('bad frame')
        return {'ok': x.frame_id}
    conn = AsyncLatest(FunctionModule('f', boom), src)
    conn.start()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        for i in range(3):
            src.publish(make_frame(i))
            time.sleep(0.02)
    assert wait_until(lambda: conn.idle)
    conn.stop()
    assert conn.errors == 1 and conn.value.read().frame_id == 2


def test_forkjoin_reserved():
    with pytest.raises(NotImplementedError):
        ForkJoin()


# ---------------------------------------------------------------------------
# Main chain
# ---------------------------------------------------------------------------

def make_chain(**kw):
    bus = ResultBus()
    sub = bus.subscribe('capture', maxsize=2)
    log = FrameLog()
    chain = MainChain(sub, frame_log=log, **kw)
    return bus, chain, log


def publish(bus, i, img=None):
    bus.publish(WorkerResult(time.time(), {'frame': img if img is not None else np.zeros((4, 4), np.uint8)},
                             'capture', frame_id=i, meta={'t_capture_ns': now_ns(), 't_capture_source': 1,
                                                          't_arrival_ns': now_ns()}))


def test_inline_modules_run_in_order_with_timings_and_log():
    _, chain, log = make_chain()
    order = []
    chain.add(FunctionModule('a', lambda p: order.append('a') or 1))
    chain.add(FunctionModule('b', lambda p: order.append('b') or p.get('a') + 1,
                             log_fields=lambda out: {'value': out}))
    pk = chain.process(make_frame(7))
    assert order == ['a', 'b'] and pk.results == {'a': 1, 'b': 2}
    assert set(pk.timings) == {'a', 'b'}
    cols = log.arrays()
    assert cols['frame_id'].tolist() == [7] and cols['b.value'].tolist() == [2]
    assert 'dur_us.a' in cols and cols['error'].tolist() == [0]


def test_duplicate_module_names_rejected():
    _, chain, _ = make_chain()
    chain.add(FunctionModule('a', lambda p: 1))
    with pytest.raises(ValueError):
        chain.add(FunctionModule('a', lambda p: 2))


def test_exception_affects_only_its_frame():
    _, chain, log = make_chain()
    after = []

    def maybe_fail(p):
        if p.frame_id == 1:
            raise RuntimeError('boom')
        return p.frame_id
    chain.add(FunctionModule('a', maybe_fail))
    chain.add(FunctionModule('b', lambda p: after.append(p.frame_id)))
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        for i in range(3):
            chain.process(make_frame(i))
    assert after == [0, 2]
    assert log.array('error').tolist() == [0, 1, 0]
    assert log.errors[0][0] == 1 and 'boom' in log.errors[0][1]
    _, chain2, _ = make_chain(fail_fast=True)
    chain2.add(FunctionModule('a', maybe_fail))
    with pytest.raises(RuntimeError):
        chain2.process(make_frame(1))


def test_updates_apply_at_frame_boundaries():
    _, chain, log = make_chain()

    class Param(Module):
        name = 'p'
        k = 1

        def step(self, packet):
            return self.k
    chain.add(Param())
    chain.process(make_frame(0))
    chain.update('p', k=5)
    assert chain.module('p').k == 1                  # not applied until the next frame
    pk = chain.process(make_frame(1))
    assert pk.results['p'] == 5
    assert log.array('params_changed').tolist() == [-1, 1]


def test_live_mode_skips_to_newest_and_counts():
    bus, chain, log = make_chain()
    chain.add(FunctionModule('slow', lambda p: time.sleep(0.02)))
    chain.start()
    for i in range(60):
        publish(bus, i)
        time.sleep(0.002)
    assert wait_until(lambda: chain.idle)
    chain.stop()
    log.flush()
    ids = log.array('frame_id').tolist()
    assert ids[-1] == 59 and len(ids) < 60
    assert chain.skipped > 0
    assert chain.processed + chain.skipped + bus.drop_counts()['capture'][0] == 60


def test_budget_warning_for_slow_inline_module():
    _, chain, _ = make_chain(fps=500)               # budget 1.4 ms
    chain.add(FunctionModule('slow', lambda p: time.sleep(0.003)))
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter('always')
        for i in range(201):
            chain.process(make_frame(i))
    assert chain.budget_exceeded >= 1
    assert any('exceeds its budget' in str(x.message) for x in w)


def test_main_chain_unaffected_by_slow_async_lossless_consumer():
    bus, chain, log = make_chain()
    img = np.random.default_rng(0).integers(0, 255, (240, 320), np.uint8)
    chain.add(FunctionModule('work', lambda p: float(cv2.GaussianBlur(p.frame.image, (0, 0), 2).mean())))

    def run(n):
        chain.start()
        for i in range(n):
            publish(bus, i, img)
            time.sleep(1 / 200)
        assert wait_until(lambda: chain.idle)
        chain.stop()

    run(200)
    base = log.array('dur_us.work').copy()
    base_skipped = chain.skipped
    base_processed = chain.processed

    class Heavy(Module):
        name = 'heavy'

        def step_batch(self, xs):
            time.sleep(0.02)                         # slow paradigm code (releases the GIL)
            a = np.random.default_rng(1).random((300, 300))
            for _ in range(5):
                a = a @ a.T / 300                    # NumPy work (releases the GIL)
            return [{'frame_id': x.frame_id} for x in xs]
    task = AsyncLossless(Heavy(), chain.output, lag_warning_ms=1e6)
    task.start()
    run(200)
    assert wait_until(lambda: task.idle, 5)
    task.stop()
    with_task = log.array('dur_us.work')[len(base):]
    # every frame the chain processed reached the task: nothing lost
    assert task.processed == chain.processed - base_processed and task.overflow == 0
    assert np.median(with_task) < 3 * np.median(base) + 200      # µs; chain timing unaffected
    assert chain.skipped - base_skipped < 20


def test_read_latest_logs_alignment_and_replay_plan_reproduces_it():
    bus, chain, log = make_chain()
    pose = AsyncLatest(FunctionModule('pose', lambda p: {'pose': p.frame_id * 10}),
                       chain.output, history=1000)
    chain.add_latest_source(pose)
    merged = []
    chain.add(FunctionModule('merge', lambda p: merged.append(
        (p.frame_id, (p.read_latest('pose') or None) and p.read_latest('pose').value.value))))
    pose.start()
    for i in range(30):
        chain.process(make_frame(i))
        time.sleep(0.002)
    assert wait_until(lambda: pose.idle)
    cols = log.arrays()
    src = cols['merge.pose.frame_id']
    assert src[0] == -1                               # nothing available on the first frame
    assert np.all(src[1:] < cols['frame_id'][1:])     # always an older frame
    assert np.all(np.isfinite(cols['merge.pose.age_us'][1:]))

    # Replay with the recorded plan pairs every frame with the same source frame.
    plan = merge_plan_from_log(cols)
    bus2, chain2, log2 = make_chain(mode='replay', merge_plan=plan)
    pose2 = AsyncLatest(FunctionModule('pose', lambda p: {'pose': p.frame_id * 10}),
                        chain2.output, history=1000)
    chain2.add_latest_source(pose2)
    chain2.add(FunctionModule('merge', lambda p: p.read_latest('pose')))
    pose2.start()
    for i in range(30):
        chain2.process(make_frame(i))
    pose.stop()
    pose2.stop()
    src2 = log2.array('merge.pose.frame_id')
    assert src2[1:].tolist() == src[1:].tolist()


# ---------------------------------------------------------------------------
# Frame log
# ---------------------------------------------------------------------------

def test_frame_log_columns_fill_and_upcast(tmp_path):
    h5py = pytest.importorskip('h5py')
    log = FrameLog()
    log.log({'frame_id': 0, 'x': 1})
    log.log({'frame_id': 1, 'x': 2.5, 'new': 3.0})
    log.log({'frame_id': 2, 'error_message': 'oops'})
    cols = log.arrays()
    assert cols['frame_id'].tolist() == [0, 1, 2]
    assert cols['x'][:2].tolist() == [1.0, 2.5] and np.isnan(cols['x'][2])
    assert np.isnan(cols['new'][0]) and cols['new'][1] == 3.0
    assert log.errors == [(2, 'oops')]
    with h5py.File(tmp_path / 'l.h5', 'w') as f:
        log.save(f.create_group('log'))
        assert f['log/frame_id'][:].tolist() == [0, 1, 2]
        assert f['log/errors/message'][0].decode() == 'oops'


def test_frame_log_thread_and_memory_bounded():
    log = FrameLog()
    log.start()
    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    _, chain, _ = make_chain()
    chain.frame_log = log
    chain.add(FunctionModule('a', lambda p: 1, log_fields=lambda o: {'v': o}))
    img = np.zeros((4, 4), np.uint8)
    for i in range(100_000):
        chain.process(make_frame(i, img, t=i))
    log.stop()
    grown = tracemalloc.get_traced_memory()[0] - before
    tracemalloc.stop()
    assert len(log) == 100_000
    assert grown < 40e6        # ~15 columns x 8 B x 100k = 12 MB, plus chunk slack


# ---------------------------------------------------------------------------
# Replay through VideoThread
# ---------------------------------------------------------------------------

def _make_recording(tmp_path, n=40):
    path = str(tmp_path / 'rec.avi')
    w = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*'MJPG'), 30, (120, 100), False)
    for i in range(n):
        f = np.full((100, 120), 255, np.uint8)
        cv2.circle(f, (20 + 2 * i, 50), 8, 0, -1)
        w.write(f)
    w.release()
    ids = [100 + 2 * i for i in range(n)]              # original ids with gaps (dropped frames)
    with open(str(tmp_path / 'rec.frames.csv'), 'w', newline='') as f:
        wr = csv.writer(f)
        wr.writerow(['frame_id', 'camera_frame_id', 't_capture_ns', 't_capture_source',
                     't_arrival_ns', 'hw_timestamp_ns', 'wall_time'])
        for k, fid in enumerate(ids):
            wr.writerow([fid, '', 5_000_000_000 + k * 4_761_905, 0, '', '', 1700000000.0 + k / 210])
    return path, ids


def test_replay_is_deterministic_and_uses_sidecar(tmp_path):
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'devel'))
    from replay_session import replay
    path, ids = _make_recording(tmp_path)
    a = replay(path, threshold=128, minarea=10).frame_log.arrays()
    b = replay(path, threshold=128, minarea=10).frame_log.arrays()
    assert a['frame_id'].tolist() == ids
    assert np.all(a['t_capture_source'] == int(CaptureClock.SIDECAR))
    assert a['t_capture_ns'][1] - a['t_capture_ns'][0] == 4_761_905
    for k in ('frame_id', 't_capture_ns', 'contour_tracker.x', 'contour_tracker.y', 'contour_tracker.area'):
        assert np.array_equal(a[k], b[k]), k
    assert a['contour_tracker.x'][5] == pytest.approx(30, abs=2)


def test_replay_without_sidecar_uses_file_clock(tmp_path):
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'devel'))
    from replay_session import replay
    path, _ = _make_recording(tmp_path, n=10)
    os.remove(str(tmp_path / 'rec.frames.csv'))
    a = replay(path, minarea=10).frame_log.arrays()
    assert a['frame_id'].tolist() == list(range(10))
    assert np.all(a['t_capture_source'] == int(CaptureClock.FILE))
