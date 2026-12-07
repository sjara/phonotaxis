"""
Example 5 - Threshold detector: Observation variables -> a level and events.

Module:  phonotaxis.detectors.ThresholdDetector, inline in the main chain.
Input:   the Observation of each frame (here: velocity).
Output:  a debounced level (.active) and Events 'fastin' when the condition
         starts to hold and 'fastout' when it stops.

The condition is that every listed variable is inside its range, here
velocity >= --low.  Hysteresis widens the range once the condition holds
(velocity must fall below low - hysteresis to end it), so noise near the
threshold does not produce a burst of in/out events.  min_dwell_s adds a
minimum duration in capture time.

The same detector, configured with more variables, is the "contingency" of
the locomotion paradigm: {'velocity': (100, None), 'angular_velocity': (2, 10)}.

What to look for:
  * the bar shows the velocity, the threshold (red) and the hysteresis band;
    the level and the events follow it;
  * [h] switches the hysteresis off and on: without it, more events while
    the speed hovers near the threshold;
  * [+]/[-] move the threshold (update_module, applied between frames).
    The synthetic figure-8 moves at about 160-380 px/s.

Try:
    python ex05_threshold_detector.py --source synthetic
    python ex05_threshold_detector.py --source mouse --low 400
"""

import collections

from PyQt6 import QtCore, QtGui

import common
from phonotaxis.detectors import ThresholdDetector


class ThresholdExample(common.ExampleWindow):
    def __init__(self, args):
        vt = common.make_video_thread(args)
        self.low = args.low
        self.hyst = args.hysteresis
        self.det = ThresholdDetector('fast', {'velocity': (self.low, None)},
                                     hysteresis={'velocity': self.hyst}, min_dwell_s=args.dwell)
        vt.add_module(self.det)
        super().__init__('Example 5: threshold detector', args, vt,
                         intro='Input: Observation (velocity).  Output: level .active and '
                               'Events fastin/fastout.')
        self.counts = collections.Counter()
        self.velocity = 0.0
        vt.event_emitted.connect(self.on_event)
        self.key('h', 'hysteresis on/off', self.toggle_hysteresis)
        self.key('+', 'threshold +25 px/s', lambda: self.set_low(self.low + 25))
        self.key('-', 'threshold -25 px/s', lambda: self.set_low(max(0.0, self.low - 25)))
        self.video_widget.add_overlay(self.draw_bar)
        self.every(100, self.update_status)
        self.start()

    def set_low(self, low):
        self.low = low
        self.video_thread.update_module('fast', ranges={'velocity': (low, None)})
        self.log(f'threshold: velocity >= {low:.0f} px/s')

    def toggle_hysteresis(self):
        self.hyst = 0.0 if self.hyst else self.args.hysteresis or 40.0
        self.video_thread.update_module('fast', hysteresis={'velocity': self.hyst})
        self.log(f'hysteresis: {self.hyst:.0f} px/s')

    def on_event(self, e):
        self.counts[e.name] += 1
        self.log(f'{e.name:8s} frame {e.frame_id:6d}')

    def draw_bar(self, painter, sx, sy):
        scale = 0.8                                     # px of bar per px/s
        x0, y0, h = 20, 20, 18
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        color = QtGui.QColor(60, 200, 60) if self.det.active else QtGui.QColor(120, 120, 120)
        painter.setBrush(color)
        painter.drawRect(QtCore.QRectF(x0, y0, min(self.velocity, 750) * scale, h))
        painter.setBrush(QtGui.QColor(255, 80, 80, 70))
        painter.drawRect(QtCore.QRectF(x0 + (self.low - self.hyst) * scale, y0 - 4, self.hyst * scale, h + 8))
        painter.setPen(QtGui.QPen(QtGui.QColor(230, 30, 30), 3))
        painter.drawLine(QtCore.QPointF(x0 + self.low * scale, y0 - 6), QtCore.QPointF(x0 + self.low * scale, y0 + h + 6))
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)

    def update_status(self):
        item = self.video_thread.chain.last_packet.read()
        obs = None if item is None else item.value.get('kinematics')
        if obs is not None:
            self.velocity = obs.velocity if obs.valid else 0.0
        self.set_status(
            f'velocity        {self.velocity:7.1f} px/s\n'
            f'threshold       >= {self.low:.0f} px/s\n'
            f'hysteresis      {self.hyst:.0f} px/s (ends below {self.low - self.hyst:.0f})\n'
            f'min_dwell_s     {self.det.edge.min_dwell_in_ns / 1e9 if hasattr(self.det, "edge") else self.args.dwell}\n\n'
            f'level (.active) {self.det.active}\n\n'
            f'events: ' + ', '.join(f'{k} {v}' for k, v in sorted(self.counts.items())))

    def finish(self):
        logged = self.video_thread.events.events()
        log = self.video_thread.frame_log.arrays()
        common.report(events=len(logged), counts=dict(collections.Counter(e.name for e in logged)),
                      frames=len(log['frame_id']))


if __name__ == '__main__':
    p = common.parser(__doc__)
    p.add_argument('--low', type=float, default=300.0, help='velocity threshold (px/s)')
    p.add_argument('--hysteresis', type=float, default=40.0, help='hysteresis (px/s)')
    p.add_argument('--dwell', type=float, default=0.0, help='min_dwell_s')
    args = p.parse_args()
    common.run(lambda: ThresholdExample(args))
