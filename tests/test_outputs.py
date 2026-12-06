"""Tests for branch 4: event source times, the control thread, and outputs that bypass the GUI."""
import gc
import threading
import time

import h5py
import numpy as np
import pytest
from PyQt6 import QtCore

from phonotaxis import controller
from phonotaxis.controlthread import ControlThread
from phonotaxis.latest import LatestValue
from phonotaxis.soundengine import PannedTone, StreamingSoundPlayer
from phonotaxis.statemachine import StateMachine
from phonotaxis.statematrix import StateMatrix
from phonotaxis.timing import CaptureClock

from tests.test_soundengine import FakeStream, run_blocks
from tests.test_observation_task import _make_recording, _replay


def _start(ctrl, matrix):
    ctrl.set_state_matrix(matrix)
    ctrl.start()
    ctrl.ready_to_start_trial()


def _two_input_matrix():
    sm = StateMatrix(inputs=['A', 'B'], outputs=[])
    sm.add_state(name='wait', statetimer=np.inf, transitions={'Ain': 'got'})
    sm.add_state(name='got', statetimer=np.inf, transitions={'Bin': 'wait'})
    return sm


# ---------------------------------------------------------------------------
# 4.1 Source times
# ---------------------------------------------------------------------------

def test_source_time_is_logged_and_saved(qtbot, tmp_path):
    ctrl = controller.SessionController(create_gui=False)
    m = _two_input_matrix()
    _start(ctrl, m)
    t_src = time.perf_counter_ns() - 3_000_000
    ctrl.state_machine.process_input(m.events['Ain'], source_time=t_src, source_clock=int(CaptureClock.CAMERA))
    ctrl.state_machine.process_input(m.events['Bin'])
    df = ctrl.get_events()
    row = df[df.event == m.events['Ain']].iloc[0]
    assert row.source_timestamp == t_src and row.t_capture_source == 0
    assert df[df.event == m.events['Bin']].iloc[0].source_timestamp == -1
    assert df[df.event == -1].iloc[0].t_capture_source == -1          # forced transition
    path = str(tmp_path / 'e.h5')
    with h5py.File(path, 'w') as f:
        ctrl.append_to_file(f)
    with h5py.File(path, 'r') as f:
        g = f['events']
        assert t_src in g['source_timestamp'][:]
        t0, p0 = g.attrs['clock_pair_time'], g.attrs['clock_pair_perf_counter_ns']
        # perf_counter -> time.time conversion is consistent with the session start
        assert abs(t0 + (t_src - p0) / 1e9 - time.time()) < 5.0
    ctrl.stop()


def test_source_time_survives_suspension(qtbot):
    sm = StateMachine()
    m = _two_input_matrix()
    sm.set_state_matrix(m.get_matrix(), m.get_timer_event_index())
    sm.set_state_timers(m.get_state_timers())
    sm.set_state_outputs(m.get_outputs())
    log = []
    sm.eventLogged.connect(lambda *a: log.append(a))
    sm.start()
    sm.force_state(1)
    sm.pause()
    sm.process_input(m.events['Ain'], source_time=42, source_clock=1)
    sm.resume()
    srcs = [(a[0], a[3], a[4]) for a in log if a[0] == m.events['Ain']]
    assert srcs == [(m.events['Ain'], 42, 1), (m.events['Ain'], 42, 1)]   # logged when queued and when processed
    assert sm.current_state == m.states['got']


def test_post_event_from_a_worker_thread_unthreaded(qtbot):
    """Without a control thread, events from other threads are queued to the GUI thread."""
    ctrl = controller.SessionController(create_gui=False)
    m = _two_input_matrix()
    _start(ctrl, m)
    seen = []
    ctrl.state_machine.eventLogged.connect(lambda *a: seen.append(QtCore.QThread.currentThread()),
                                           QtCore.Qt.ConnectionType.DirectConnection)
    t = threading.Thread(target=ctrl.state_machine.post_event, args=(m.events['Ain'], 7, 0))
    t.start()
    t.join()
    qtbot.waitUntil(lambda: ctrl.state_machine.current_state == m.states['got'], timeout=1000)
    assert seen[-1] is QtCore.QCoreApplication.instance().thread()
    assert ctrl.source_timestamps[-1] == 7
    ctrl.stop()


# ---------------------------------------------------------------------------
# 4.2 Control thread
# ---------------------------------------------------------------------------

def _timer_matrix(n_inputs):
    """Two states that alternate on 5 ms timers; every input loops to the same state."""
    inputs = [f'i{k}' for k in range(n_inputs)]
    sm = StateMatrix(inputs=inputs, outputs=[])
    sm.add_state(name='a', statetimer=0.005, transitions={'Tup': 'b', **{f'{i}in': 'a' for i in inputs}})
    sm.add_state(name='b', statetimer=0.005, transitions={'Tup': 'a', **{f'{i}in': 'b' for i in inputs}})
    return sm


def test_post_event_from_8_threads_with_timers_running(qtbot):
    # Collect garbage left by earlier tests (e.g. ControllerGUI widgets) here, in the
    # GUI thread: otherwise a cycle collection triggered in a poster thread can
    # destroy GUI-thread QObjects off-thread and crash (a PyQt hazard).
    gc.collect()
    ctrl = controller.SessionController(create_gui=False, threaded=True)
    try:
        sm = ctrl.state_machine
        assert sm.thread() is ctrl.control_thread
        m = _timer_matrix(8)
        _start(ctrl, m)
        threads_seen = set()
        sm.eventLogged.connect(lambda *a: threads_seen.add(QtCore.QThread.currentThread()),
                               QtCore.Qt.ConnectionType.DirectConnection)
        N = 300

        def poster(k):
            idx = m.events[f'i{k}in']
            for seq in range(N):
                sm.post_event(idx, source_time=k * 1_000_000 + seq, source_clock=1)
                if seq % 50 == 0:
                    time.sleep(0.001)

        ts = [threading.Thread(target=poster, args=(k,)) for k in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        qtbot.waitUntil(lambda: sum(1 for s in ctrl.source_timestamps if s >= 0) >= 8 * N, timeout=5000)
        ev = np.array(ctrl.events)
        src = np.array(ctrl.source_timestamps)
        tup = m.events['Tup']
        assert (ev == tup).sum() > 0                                   # timers kept firing
        for k in range(8):
            mine = src[ev == m.events[f'i{k}in']]
            assert len(mine) == N                                      # none lost or duplicated
            assert np.array_equal(mine, k * 1_000_000 + np.arange(N))  # in posting order
        assert threads_seen == {ctrl.control_thread}
        ctrl.stop()
    finally:
        ctrl.close_control_thread()
    assert ctrl.state_machine.thread() is QtCore.QCoreApplication.instance().thread()


def test_threaded_session_runs_trials_and_control_calls_block(qtbot):
    ctrl = controller.SessionController(create_gui=False, threaded=True)
    try:
        m = StateMatrix(inputs=['L'], outputs=['ValveL'])
        m.add_state(name='wait', statetimer=np.inf, transitions={'Lin': 'reward'})
        m.add_state(name='reward', statetimer=0.01, transitions={'Tup': 'END'}, outputsOn=['ValveL'])
        trials = []

        def prepare(n):
            trials.append(n)
            ctrl.set_state_matrix(m)          # blocking marshalled calls
            ctrl.ready_to_start_trial()
        ctrl.prepare_next_trial.connect(prepare)
        ctrl.start()
        assert ctrl.state_machine.current_state == m.states['wait']   # done when start() returned
        for _ in range(3):
            n = len(trials)
            ctrl.state_machine.post_event(m.events['Lin'])
            qtbot.waitUntil(lambda: len(trials) > n, timeout=2000)
        ctrl.stop()
        assert trials[:4] == [0, 1, 2, 3]
        df = ctrl.get_events(use_names=True)
        assert (df.event_str == 'Lin').sum() == 3
        with pytest.raises(ValueError):
            ctrl.state_machine.force_state(99)                         # exception crosses threads
    finally:
        ctrl.close_control_thread()


# ---------------------------------------------------------------------------
# 4.3 End to end: detector -> state machine -> sound; steering -> audio callback
# ---------------------------------------------------------------------------

STEER_ON, STEER_OFF, TONE = 100, 101, 1


def test_zone_event_to_trigger_and_steering_to_callback(qtbot, tmp_path):
    from phonotaxis.detectors import ControlMapper
    from phonotaxis.videomodule import VideoInterface

    path = _make_recording(tmp_path)
    ctrl = controller.SessionController(create_gui=False, threaded=True)
    player = StreamingSoundPlayer(samplerate=8000, blocksize=64, stream_factory=FakeStream,
                                  steered_sound=PannedTone(freq=500.0))
    player.set_sound(TONE, np.ones(200, np.float32) * 0.1)
    player.set_steering_enabled(False)
    player.connect_state_machine(ctrl.state_machine, steering_on=STEER_ON, steering_off=STEER_OFF)
    try:
        m = StateMatrix(inputs=['Z'], outputs=[])
        # replay runs much faster than real time: every event must be expected where it arrives
        m.add_state(name='wait', statetimer=np.inf, transitions={'Zin': 'steer'})
        m.add_state(name='steer', statetimer=np.inf, transitions={'Zout': 'tone'}, integerOut=STEER_ON)
        m.add_state(name='tone', statetimer=0.0, transitions={'Tup': 'quiet'}, integerOut=TONE)
        m.add_state(name='quiet', statetimer=np.inf, transitions={}, integerOut=STEER_OFF)
        _start(ctrl, m)
        holder = {}

        def setup(vt):
            holder['vi'] = VideoInterface(vt, zones={'Z': ('rectangular', (60, 0, 90, 100))})
            holder['vi'].connect_state_machine(ctrl.state_machine)
            vt.add_module(ControlMapper('azimuth', 'x', in_range=(20, 138), out_range=(-1, 1),
                                        output=player.steering))
        vt = _replay(path, setup)
        qtbot.waitUntil(lambda: ctrl.state_machine.current_state == m.states['quiet'], timeout=3000)

        # the zone events reached the state machine with the frame's capture time and clock
        df = ctrl.get_events(use_names=True)
        zin = df[df.event_str == 'Zin'].iloc[0]
        log = vt.frame_log.arrays()
        k = int(np.where(log['frame_id'] == 20)[0][0])
        assert zin.source_timestamp == log['t_capture_ns'][k]
        assert zin.t_capture_source == int(CaptureClock.SIDECAR)
        assert not player.steering_enabled                              # switched on, then off
        steer_rows = df[df.next_state_str == 'steer']
        assert len(steer_rows) == 1

        # the triggered tone and the steering value reach the audio callback
        player.set_steering_enabled(True)
        run_blocks(player, 3, frames=64, dac_delay=0.0)
        dac = player.get_log()
        assert dac['first_sound_id'][0] == TONE
        assert dac['frame_id'][0] == 59                                 # newest steering value
        assert player.steering.read().value['azimuth'] == pytest.approx(1.0)
        with h5py.File(str(tmp_path / 's.h5'), 'w') as f:
            player.append_to_file(f)
            assert f['soundLog/frame_id'][0] == 59
        ctrl.stop()
    finally:
        ctrl.close_control_thread()


def test_task_control_output_written_with_frame(qtbot, tmp_path):
    from phonotaxis.pipeline import TaskOutput
    from phonotaxis.task import TaskLogic

    class Steer(TaskLogic):
        name = 'steer'

        def step(self, obs):
            return TaskOutput(obs.frame_id, obs.t_capture_ns, control={'gain': 0.5 if obs.valid else 0.0})

    path = _make_recording(tmp_path, n=20)
    out = LatestValue()
    vt = _replay(path, lambda vt: vt.add_task(Steer(), control_output=out))
    item = out.read()
    assert item.frame_id == 19 and item.value == {'gain': 0.5}
    assert item.t_capture_ns == vt.frame_log.array('t_capture_ns')[-1]


def test_control_thread_release_without_adopt_is_safe(qtbot):
    ct = ControlThread()
    sm = StateMachine()
    ct.release(sm)
    assert not ct.isRunning()


def test_gc_guard_collects_in_gui_thread_only(qtbot):
    from phonotaxis import gcguard
    was = gc.isenabled()
    guard = gcguard.GuiThreadGC(interval_ms=10, full_every=2).start()
    try:
        assert not gc.isenabled()
        qtbot.waitUntil(lambda: guard.ticks >= 4, timeout=2000)
    finally:
        guard.stop()
    assert gc.isenabled() == was
