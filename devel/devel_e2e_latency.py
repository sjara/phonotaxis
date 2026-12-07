#!/usr/bin/env python3
"""
End-to-end latency test: LED in the camera's view -> tone from the sound card.

An Arduino output drives an LED that the camera sees.  At random intervals
the LED is switched on.  A brightness detector on the video (a ProcessWorker,
like any paradigm worker) reports a point inside a video zone while the LED is
lit.  Two event paths can be measured (``--path``):

    chain (default): camera -> capture thread -> main chain
        (inline LED detector -> edge event) -> EventRouter -> post_event
        -> state machine thread (the GUI thread, or a ControlThread with
        --threaded) -> integerOutput -> sound player.play() -> sound card
    legacy: camera -> capture thread -> worker thread -> VideoThread display
        tick -> Qt queue -> GUI thread: VideoInterface zone edge
        -> StateMachine.process_input -> integerOutput -> play() -> sound card

Measure physically with an oscilloscope (or a 2-channel line-in): channel 1
on the Arduino LED pin, channel 2 on the sound card output.  The onset-to-onset
delay is the true end-to-end latency.  The script also writes a per-trial CSV
with the software times of each step (perf_counter clock) and the per-hop
probe summary, so the physical total can be split into
camera / pipeline / GUI and state machine / sound terms.

The same test calibrates config.CAMERA_LATENCY_OFFSET_MS for a camera: it is
the median delay from LED onset to the t_capture of the first lit frame,
measured with a camera without hardware timestamps.

Not run on hardware yet: check the pin, the ROI and the threshold on the rig
(--preview prints the ROI brightness once per second).

Example:
    python devel/devel_e2e_latency.py --source aravis:0 --led-pin ValveL \\
        --roi 720,540,40 --trials 200 --out e2e.csv
"""

import argparse
import csv
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from devel_sources import open_source  # noqa: E402

from PyQt6.QtCore import QTimer  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from phonotaxis import config  # noqa: E402
from phonotaxis.resultbus import SharedBuffer, WorkerResult  # noqa: E402
from phonotaxis.soundmodule import Sound, create_player  # noqa: E402
from phonotaxis.statemachine import StateMachine  # noqa: E402
from phonotaxis.statematrix import StateMatrix  # noqa: E402
from phonotaxis.timing import now_ns, probes, summarize_ms  # noqa: E402
from phonotaxis.videomodule import EventRouter, VideoInterface, VideoThread  # noqa: E402
from phonotaxis.detectors import EdgeDetector  # noqa: E402
from phonotaxis.pipeline import Module  # noqa: E402
from phonotaxis.videoworkers import ProcessWorker  # noqa: E402

TONE_ID = 1


class BrightnessDetector:
    """Report the ROI centre as the tracked point while the ROI is brighter than threshold."""

    def __init__(self, roi, threshold):
        self.cx, self.cy, self.r = roi
        self.threshold = threshold
        self.last_mean = 0.0
        self.first_lit = {}     # trial number -> (frame_id, t_capture_ns)
        self.trial = -1

    def __call__(self, msg):
        frame = msg.data['frame']
        y0, y1 = max(self.cy - self.r, 0), self.cy + self.r
        x0, x1 = max(self.cx - self.r, 0), self.cx + self.r
        self.last_mean = float(frame[y0:y1, x0:x1].mean())
        lit = self.last_mean > self.threshold
        if lit and self.trial >= 0 and self.trial not in self.first_lit:
            self.first_lit[self.trial] = (msg.frame_id, msg.meta.get('t_capture_ns'))
        point = (self.cx, self.cy) if lit else (-1, -1)
        return {'frame': frame, 'points': (point,)}


class LedModule(Module):
    """Inline main-chain version: the same brightness test, edges as events."""
    name = 'led'

    def __init__(self, detector):
        self.detector = detector
        self.edge = EdgeDetector('led', source='led')

    def step(self, packet):
        f = packet.frame
        msg = WorkerResult(f.wall_time, {'frame': f.image}, 'capture', frame_id=f.frame_id,
                           meta={'t_capture_ns': f.t_capture_ns})
        lit = self.detector(msg)['points'][0][0] >= 0
        ev = self.edge.update(lit, f.frame_id, f.t_capture_ns)
        if ev is not None:
            packet.events.append(ev)
        return lit


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--source', required=True, help='cv2:N, aravis:N, pyspin:N (or synthetic for a dry run; phonotaxis/sources.py)')
    p.add_argument('--fps', type=float, default=None)
    p.add_argument('--led-pin', required=True, help='Name of an output in config.OUTPUT_PINS')
    p.add_argument('--roi', required=True, help='x,y,r of the LED in the image (pixels)')
    p.add_argument('--threshold', type=float, default=128.0, help='Mean ROI brightness that counts as lit')
    p.add_argument('--trials', type=int, default=200)
    p.add_argument('--interval', type=float, nargs=2, default=(0.7, 1.5),
                   help='Random interval between LED onsets (s)')
    p.add_argument('--led-on', type=float, default=0.1, help='LED on time (s)')
    p.add_argument('--tone', type=float, nargs=2, default=(4000.0, 0.05), metavar=('FREQ', 'DUR'))
    p.add_argument('--out', default='e2e_latency.csv')
    p.add_argument('--preview', action='store_true', help='Only print the ROI brightness; no trials')
    p.add_argument('--path', choices=('chain', 'legacy'), default='chain',
                   help='Event path to measure (see the description)')
    p.add_argument('--threaded', action='store_true',
                   help='Run the state machine on its own ControlThread')
    args = p.parse_args()
    roi = tuple(int(v) for v in args.roi.split(','))

    from pyfirmata2 import Arduino
    app = QApplication(sys.argv)
    probes.enable()

    board = Arduino(config.ARDUINO_PORT)
    led = board.get_pin(f'd:{config.OUTPUT_PINS[args.led_pin]}:o')
    led.write(0)

    source = open_source(args.source)
    if args.fps:
        source.set_fps(args.fps)
    vt = VideoThread(source, tracking=False)
    detector = BrightnessDetector(roi, args.threshold)
    if args.path == 'chain':
        vt.add_module(LedModule(detector))
    else:
        worker = ProcessWorker(detector, SharedBuffer(), name='led_detector',
                               bus=vt.result_bus, subscribe_to='capture', latest_only=True)
        vt.add_process_worker(worker)

    player = create_player()
    tone = Sound(args.tone[1], getattr(config, 'ALSA_SAMPLERATE', 44100)
                 if getattr(config, 'SOUND_BACKEND', '') == 'alsa' else 44100, nchannels=2)
    tone.add_tone(args.tone[0], amp=0.5, channel='all')
    tone.apply_rise_fall()
    player.set_sound(TONE_ID, tone)

    sm_def = StateMatrix(inputs=['led'], outputs=[])
    sm_def.add_state(name='wait', transitions={'ledin': 'tone'})
    sm_def.add_state(name='tone', statetimer=0.0, transitions={'Tup': 'wait'}, integerOut=TONE_ID)
    sm = StateMachine()
    sm.set_state_matrix(sm_def.get_matrix(), sm_def.get_timer_event_index())
    sm.set_state_timers(sm_def.get_state_timers())
    sm.set_state_outputs(sm_def.get_outputs())
    sm.set_integer_outputs(sm_def.get_integer_outputs())
    control_thread = None
    if args.threaded:
        from phonotaxis.controlthread import ControlThread
        control_thread = ControlThread()
        control_thread.adopt(sm)

    if args.path == 'chain':
        vi = EventRouter(vt, inputs=['led'])
    else:
        vi = VideoInterface(zones={'led': ('circular', roi)})
        vt.frame_processed.connect(vi.on_frame_processed)
    vi.connect_state_machine(sm)

    trials = []          # dicts per trial
    play_times = []

    def timed_play(sound_id):
        if sound_id == TONE_ID:
            play_times.append(now_ns())
        player.play(sound_id)
    sm.integerOutput.connect(timed_play)

    rng = np.random.default_rng()

    def led_off():
        led.write(0)

    def next_trial():
        n = len(trials)
        if n >= args.trials:
            finish()
            return
        detector.trial = n
        n_play = len(play_times)
        trials.append({'trial': n, 't_led_cmd_ns': now_ns(), 'play_index': n_play})
        led.write(1)
        QTimer.singleShot(int(args.led_on * 1000), led_off)
        QTimer.singleShot(int(rng.uniform(*args.interval) * 1000), next_trial)

    def finish():
        led.write(0)
        vt.stop()
        rows = []
        for tr in trials:
            fid, t_cap = detector.first_lit.get(tr['trial'], (None, None))
            t_play = play_times[tr['play_index']] if tr['play_index'] < len(play_times) else None
            rows.append({
                'trial': tr['trial'],
                't_led_cmd_ns': tr['t_led_cmd_ns'],
                'first_lit_frame_id': fid,
                't_capture_first_lit_ns': t_cap,
                't_play_call_ns': t_play,
                'led_cmd_to_t_capture_ms': None if t_cap is None else (t_cap - tr['t_led_cmd_ns']) / 1e6,
                'led_cmd_to_play_ms': None if t_play is None else (t_play - tr['t_led_cmd_ns']) / 1e6,
            })
        with open(args.out, 'w', newline='') as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        print(f"Wrote {len(rows)} trials to {args.out}")
        for key in ('led_cmd_to_t_capture_ms', 'led_cmd_to_play_ms'):
            v = np.array([r[key] for r in rows if r[key] is not None])
            print(f"  {key:26s} {summarize_ms(v)}")
        chain = (['arrival', 'main.start', 'main.end', 'event.ledin', 'router'] if args.path == 'chain'
                 else ['arrival', 'led_detector.start', 'led_detector.end', 'emit', 'slot'])
        for hop, v in probes.hops(chain + ['statemachine.input', 'sound.play',
                                           'sound.play_returned']).items():
            print(f"  {hop:44s} {summarize_ms(v)}")
        print("Drops:", vt.drop_counts())
        print("Compare led_cmd_to_play_ms with the oscilloscope's LED-to-sound delay: the difference"
              "\nis the sound path (play() call to DAC output) plus the Arduino command delay.")
        if control_thread is not None:
            control_thread.release(sm)
        app.quit()

    def preview():
        print(f"ROI mean brightness {detector.last_mean:6.1f} (threshold {args.threshold})")

    vt.start()
    sm.start()
    sm.force_state(1)   # 'wait' (state 0 is the END state)
    if args.preview:
        t = QTimer()
        t.timeout.connect(preview)
        t.start(1000)
    else:
        QTimer.singleShot(2000, next_trial)
    app.exec()
    board.exit()


if __name__ == '__main__':
    main()
