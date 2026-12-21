"""
Example 7 - Events to the state machine.

Modules: VideoInterface (an EventRouter with a ZoneDetector in the main
         chain), the StateMachine in a SessionController (optionally on its
         own ControlThread), and the emulator window for the Arduino inputs
         and outputs.
Input:   pipeline events ('Portin' / 'Portout') and a button input ('Poke').
Output:  state transitions and outputs (the 'LED' output in the emulator
         window), with each event's source time logged: the capture time of
         the frame it came from.

The router numbers the events with the StateMatrix convention (video inputs
first, then Arduino inputs) and posts each one to the state machine from the
pipeline thread that produced it (state_machine.post_event), never through
the GUI thread.  With --threaded the state machine and its timers run on a
ControlThread, so even a blocked GUI cannot delay them.

The trial: wait -> (Portin or Pokein) -> LED on for 0.5 s -> end of trial.

What to look for:
  * each event in the log with its latency: when the state machine processed
    it minus the capture time of its frame;
  * [b] blocks the GUI thread for 300 ms: the latency of the next events
    grows without --threaded, and does not with --threaded;
  * the emulator's 'Poke' button gives events with no source time (-1).

Try:
    python ex07_events_to_state_machine.py --source synthetic
    python ex07_events_to_state_machine.py --source synthetic --threaded
    python ex07_events_to_state_machine.py --source mouse --threaded
"""

import time

import numpy as np

import common
from phonotaxis import controller, emulator
from phonotaxis.statematrix import StateMatrix
from phonotaxis.videomodule import VideoInterface

VIDEO_ZONES = {'Port': ('circular', (544, 240, 50))}   # on the synthetic figure-8 path
ARDUINO_INPUTS = ['Poke']
OUTPUTS = ['LED']


class EventsExample(common.ExampleWindow):
    def __init__(self, args):
        vt = common.make_video_thread(args)
        super().__init__('Example 7: events to the state machine', args, vt,
                         intro='Input: pipeline events + emulator buttons.  Output: state '
                               'transitions and outputs, each event logged with its source time.')
        # 1. The controller and its state machine (on a ControlThread with --threaded)
        self.ctrl = controller.SessionController(create_gui=False, threaded=args.threaded)
        # 2. Video events: zones evaluated in the main chain, posted to the state machine
        self.router = VideoInterface(vt, zones=VIDEO_ZONES)
        self.router.connect_state_machine(self.ctrl.state_machine)
        # 3. Arduino events from the emulator window, numbered after the video events
        self.emu = emulator.EmulatorWidget(inputs=ARDUINO_INPUTS, outputs=OUTPUTS,
                                           event_offset=len(self.router.get_events()))
        self.emu.connect_state_machine(self.ctrl.state_machine)
        self.emu.setWindowTitle('Emulator (Arduino inputs and outputs)')
        self.emu.show()

        self.matrix = StateMatrix(inputs=list(VIDEO_ZONES) + ARDUINO_INPUTS, outputs=OUTPUTS)
        self.matrix.add_state(name='wait', statetimer=np.inf,
                              transitions={'Portin': 'led_on', 'Pokein': 'led_on'}, outputsOff=['LED'])
        self.matrix.add_state(name='led_on', statetimer=0.5, transitions={'Tup': 'END'}, outputsOn=['LED'])
        self.event_names = {v: k for k, v in self.matrix.events.items()}
        self.state_names = {v: k for k, v in self.matrix.get_states().items()}
        self.trials = 0
        self.latencies = []

        self.ctrl.prepare_next_trial.connect(self.prepare_next_trial)
        self.ctrl.state_machine.eventLogged.connect(self.on_event_logged)   # queued to this thread
        self.ctrl.state_machine.stateChanged.connect(self.on_state)
        self.key('b', 'block the GUI thread for 300 ms', lambda: time.sleep(0.3))
        self.log(f"events: {dict(self.matrix.events)}   threaded={args.threaded}")
        self.start()
        self.ctrl.start()                       # emits prepare_next_trial(0)

    def prepare_next_trial(self, n):
        self.trials = n
        self.ctrl.set_state_matrix(self.matrix)
        self.ctrl.ready_to_start_trial()

    def on_state(self, index):
        self.set_status(f'trial        {self.trials}\n'
                        f'state        {self.state_names.get(index, index)}\n'
                        f'threaded     {self.args.threaded}\n\n'
                        f'latency (ms, processed - capture)\n' + self.latency_summary())

    def on_event_logged(self, event, timestamp, next_state, source_time, source_clock):
        name = self.event_names.get(event, 'Tup' if event == self.matrix.get_timer_event_index() else event)
        if event < 0:
            return
        if source_time is not None and source_time >= 0 and self.ctrl.clock_pair is not None:
            t_wall0, t_perf0 = self.ctrl.clock_pair
            t_source = t_wall0 + (source_time - t_perf0) / 1e9      # perf_counter -> time.time()
            lat = (timestamp - t_source) * 1e3
            self.latencies.append(lat)
            self.log(f'{name:8s} -> {self.state_names.get(next_state, next_state):7s} latency {lat:6.2f} ms '
                     f'(clock {source_clock})')
        else:
            self.log(f'{name:8s} -> {self.state_names.get(next_state, next_state):7s} (no source time)')

    def latency_summary(self):
        if not self.latencies:
            return '  (no video events yet)'
        a = np.array(self.latencies)
        return f'  n {len(a)}  median {np.median(a):.2f}  max {a.max():.2f}'

    def closeEvent(self, event):
        self.emu.close()
        super().closeEvent(event)

    def finish(self):
        self.ctrl.stop()
        df = self.ctrl.get_events(use_names=True)
        self.ctrl.close_control_thread()
        video = df[(df.source_timestamp >= 0)]
        common.report(trials=self.trials, events=len(df), video_events=len(video),
                      portin=int((df.event_str == 'Portin').sum()),
                      latency_median_ms=float(np.median(self.latencies)) if self.latencies else None,
                      latency_max_ms=float(np.max(self.latencies)) if self.latencies else None,
                      threaded=self.args.threaded)


if __name__ == '__main__':
    p = common.parser(__doc__)
    p.add_argument('--threaded', action='store_true', help='state machine on its own ControlThread')
    args = p.parse_args()
    common.run(lambda: EventsExample(args))
