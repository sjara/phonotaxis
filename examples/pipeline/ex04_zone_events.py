"""
Example 4 - Zone detector: Observation -> zone events.

Module:  phonotaxis.detectors.ZoneDetector, added inline to the main chain
         (video_thread.add_module), so it sees every processed frame.
Input:   the Observation of each frame (x, y, valid, capture time).
Output:  Events '{zone}in' / '{zone}out', each with the frame_id and capture
         time of the frame that completed the edge, and t_onset_ns, the
         capture time where the animal actually crossed (they differ by the
         dwell time).  Frames with nothing tracked count as outside.

min_dwell_s: the animal must stay inside (or outside) this long, in capture
time, before the edge is emitted; short visits produce no events.

What to look for:
  * events in the log with their frame_id; zones fill while the animal is in;
  * [d] switches the dwell time between 0 and 0.3 s: with a dwell, quick
    passes through a zone no longer produce events, and 'dwell' in the log
    shows t_capture - t_onset;
  * [r] re-arms the zones: an animal already inside gives a new 'in'
    (VideoInterface does this when the state machine starts).

The events go to video_thread.events (the EventSink), which logs them all
(saved in /videoTracking/events).  Example 7 sends them to a state machine.

Try:
    python ex04_zone_events.py --source synthetic
    python ex04_zone_events.py --source mouse --dwell 0.2
"""

import collections

from PyQt6 import QtCore, QtGui

import common
from phonotaxis.detectors import ZoneDetector

# On the path of the 'synthetic' (figure8) camera at 640x480
ZONES = {
    'A': ('circular', (544, 240, 50)),          # cx, cy, r
    'B': ('rectangular', (50, 180, 150, 300)),  # x1, y1, x2, y2
}


class ZoneExample(common.ExampleWindow):
    def __init__(self, args):
        vt = common.make_video_thread(args)
        self.zones = ZoneDetector(ZONES, min_dwell_s=args.dwell)
        vt.add_module(self.zones)
        super().__init__('Example 4: zone events', args, vt,
                         intro='Input: Observation per frame.  Output: Events Ain/Aout, '
                               'Bin/Bout with frame_id, t_capture and t_onset.')
        self.dwell = args.dwell
        self.counts = collections.Counter()
        self.t0_ns = None
        # Events are emitted on the pipeline thread; event_emitted re-emits each
        # one in the GUI thread, which is what a display needs.
        vt.event_emitted.connect(self.on_event)
        self.key('d', 'dwell time 0 <-> 0.3 s', self.toggle_dwell)
        self.key('r', 're-arm the zones', lambda: vt.update_module('zones', rearm=True))
        self.video_widget.add_overlay(self.draw_zones)
        self.every(250, self.update_status)
        self.log(f'zones: {ZONES}   events: {self.zones.declare_events()}')
        self.start()

    def toggle_dwell(self):
        self.dwell = 0.3 if self.dwell == 0 else 0.0
        self.video_thread.update_module('zones', min_dwell_s=self.dwell)
        self.log(f'min_dwell_s = {self.dwell}')

    def on_event(self, e):
        if self.t0_ns is None:                   # capture time of the session's first frame
            first = self.video_thread.frame_log.array('t_capture_ns')
            self.t0_ns = int(first[0]) if len(first) else e.t_capture_ns
        self.counts[e.name] += 1
        dwell_ms = (e.t_capture_ns - e.t_onset_ns) / 1e6 if e.t_onset_ns else 0.0
        self.log(f'{e.name:5s} frame {e.frame_id:6d}  t={(e.t_capture_ns - self.t0_ns) / 1e9:7.3f} s  '
                 f'dwell {dwell_ms:6.1f} ms  (source: {e.source})')

    def draw_zones(self, painter, sx, sy):
        inside = self.zones.inside()
        for name, (kind, c) in ZONES.items():
            color = QtGui.QColor(52, 101, 164)
            painter.setPen(QtGui.QPen(color, 3))
            brush = QtGui.QColor(52, 101, 164, 110) if inside.get(name) else QtCore.Qt.BrushStyle.NoBrush
            painter.setBrush(brush)
            if kind == 'circular':
                painter.drawEllipse(QtCore.QPointF(c[0] * sx, c[1] * sy), c[2] * sx, c[2] * sy)
            else:
                painter.drawRect(QtCore.QRectF(c[0] * sx, c[1] * sy, (c[2] - c[0]) * sx, (c[3] - c[1]) * sy))
            painter.drawText(QtCore.QPointF(c[0] * sx + 4, c[1] * sy - 6), name)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)

    def update_status(self):
        inside = self.zones.inside()
        lines = [f'min_dwell_s  {self.dwell}', '', 'zone   inside']
        lines += [f'  {n:4s} {inside.get(n)}' for n in ZONES]
        lines += ['', 'event counts'] + [f'  {k:6s} {v}' for k, v in sorted(self.counts.items())]
        self.set_status('\n'.join(lines))

    def finish(self):
        logged = self.video_thread.events.events()
        common.report(events=len(logged), counts=dict(collections.Counter(e.name for e in logged)),
                      frames=len(self.video_thread.frame_log))


if __name__ == '__main__':
    p = common.parser(__doc__)
    p.add_argument('--dwell', type=float, default=0.0, help='min_dwell_s of the zones')
    args = p.parse_args()
    common.run(lambda: ZoneExample(args))
