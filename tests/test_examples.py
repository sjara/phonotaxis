"""
Run every pipeline example headless on the simulated camera and check the
numbers it reports (its 'RESULT {...}' line).

The examples are for people to look at; this test makes sure they keep
working as the code changes.  They run in parallel (one process each,
offscreen Qt, no sound card), so the whole set takes about as long as the
slowest one.
"""

import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLES = os.path.join(HERE, '..', 'examples', 'pipeline')
SIM = ['--source', 'synthetic', '--fps', '100']

CASES = {
    'capture': ('ex01_capture_timestamps.py', SIM + ['--duration', '3', '--drop-every', '50']),
    'capture_limited': ('ex01_capture_timestamps.py', ['--source', 'synthetic', '--fps', '50',
                                                       '--report-fps', '210', '--duration', '3']),
    'chain': ('ex02_main_chain_module.py', SIM + ['--duration', '3']),
    'kinematics_offline': ('ex03_kinematics.py', ['--offline']),
    'kinematics': ('ex03_kinematics.py', SIM + ['--duration', '3']),
    'zones': ('ex04_zone_events.py', SIM + ['--duration', '4']),
    'threshold': ('ex05_threshold_detector.py', SIM + ['--duration', '4']),
    'task_offline': ('ex06_task_logic.py', ['--offline']),
    'task': ('ex06_task_logic.py', SIM + ['--duration', '4', '--goal', '500']),
    'events': ('ex07_events_to_state_machine.py', SIM + ['--duration', '4', '--threaded']),
    'steering': ('ex08_sound_steering.py', SIM + ['--duration', '3', '--sound', 'null']),
    'recording': ('ex09_recording.py', SIM + ['--duration', '2']),
    'recording_tracking_rate': ('ex09_recording.py', ['--source', 'synthetic', '--fps', '200',
                                                      '--track-fps', '50', '--every', '4',
                                                      '--crop', '480', '--duration', '2']),
    'replay': ('ex10_replay.py', ['--seconds', '3', '--fps', '100']),
}


@pytest.fixture(scope='module')
def results(tmp_path_factory):
    env = dict(os.environ, QT_QPA_PLATFORM='offscreen')
    procs = {}
    for name, (script, args) in CASES.items():
        extra = ['--out', str(tmp_path_factory.mktemp('rec'))] if name.startswith('recording') else []
        procs[name] = subprocess.Popen([sys.executable, script] + args + extra, cwd=EXAMPLES, env=env,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out = {}
    for name, p in procs.items():
        try:
            text, _ = p.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            p.kill()
            text, _ = p.communicate()
        lines = [ln for ln in text.splitlines() if ln.startswith('RESULT ')]
        out[name] = (p.returncode, json.loads(lines[-1][7:]) if lines else None, text)
    return out


def _get(results, name):
    code, res, text = results[name]
    assert code == 0 and res is not None, f'{name} failed (exit {code}):\n{text[-3000:]}'
    return res


def test_capture_reports_camera_clock_and_drops(results):
    r = _get(results, 'capture')
    assert r['frames'] > 150
    assert r['clock_sources'] == [0]                                  # CAMERA
    assert r['camera_drops'] > 0                                       # --drop-every 50
    assert r['interval_sd_capture_ms'] < r['interval_sd_arrival_ms']


def test_capture_follows_the_measured_rate(results):
    r = _get(results, 'capture_limited')
    assert r['reported_fps'] == 210
    assert abs(r['measured_fps'] - 50) < 2 and abs(r['fps_in_use'] - 50) < 2


def test_main_chain_module_is_logged_and_timed(results):
    r = _get(results, 'chain')
    assert r['frames'] > 150
    assert {'roi_brightness.mean', 'dur_us.roi_brightness'} <= set(r['columns'])
    assert 'roi_brightness' in r['mean_step_ms']


def test_kinematics_offline_timestamp_beats_nominal(results):
    r = _get(results, 'kinematics_offline')
    assert r['error_timestamp_pct'] < 0.5
    assert r['error_nominal_pct'] > 2.0


def test_kinematics_live(results):
    r = _get(results, 'kinematics')
    assert r['valid_fraction'] > 0.9
    assert r['mean_velocity'] > 50


def test_zone_events(results):
    r = _get(results, 'zones')
    assert r['counts'].get('Ain', 0) >= 1


def test_threshold_events(results):
    r = _get(results, 'threshold')
    assert r['counts'].get('fastin', 0) >= 1


def test_task_offline(results):
    r = _get(results, 'task_offline')
    assert r['goal_frames'] == [511]
    assert r['batch_independent'] is True


def test_task_live(results):
    r = _get(results, 'task')
    assert r['goal_events'] == 1
    assert r['rows'] == r['frames']                                    # every observation, none lost
    assert r['queue_overflow'] == 0


def test_events_reach_threaded_state_machine(results):
    r = _get(results, 'events')
    assert r['portin'] >= 1
    assert r['latency_median_ms'] < 50


def test_steering_reaches_audio_blocks(results):
    r = _get(results, 'steering')
    assert r['backend'] == 'null'
    assert r['blocks_with_value'] > 0


def test_recording_selection_and_crop(results):
    r = _get(results, 'recording')
    assert r['full']['id_steps'] == [7]
    assert r['crop']['frames'] > r['full']['frames']
    assert r['crop']['crop_size'] == [[240, 240]]


def test_recording_with_slower_tracking(results):
    r = _get(results, 'recording_tracking_rate')
    assert r['tracking']['process_every'] == 4 and r['tracking']['tracked_on_grid']
    assert r['crop']['id_steps'] == [1]                             # every camera frame
    assert r['crop']['crop_size'] == [[480, 480]]
    assert r['full']['id_steps'] == [4]                                 # the tracked frames


def test_replay_is_deterministic(results):
    r = _get(results, 'replay')
    assert r['ids_match'] and r['times_match']
    assert r['clock_sources'] == [3]                                   # SIDECAR
    assert r['replays_identical'] is True
