"""
Example 3 - Kinematics: tracker output -> Observation.

Module:  phonotaxis.kinematics.Kinematics (always in the main chain, after
         the tracker; shared by every paradigm).
Input:   the centroid and orientation of each frame, and its capture time.
Output:  one Observation per frame: x, y, orientation, velocity (px/s),
         heading (rad), angular_velocity (rad/s), dt (s since the last
         tracked sample), valid (False when nothing was tracked).

dt_mode='timestamp' (default) uses the measured capture times;
dt_mode='nominal' uses frame_id differences x 1/fps, which is wrong whenever
the real interval differs from the nominal one.

Two ways to run it:

  --offline   No video, no window.  Feeds Kinematics.observe() a known path
              (a circle at a constant speed) with irregular frame intervals and
              one dropped frame, and compares the estimated speed with the
              true one in both dt modes.  This is the module on its own:
              numbers in, Observations out.

  (default)   Live: the arrow shows heading and speed.  [n] switches dt_mode,
              [+]/[-] change the smoothing window, [r] resets the history.
              Hide the blob (move the mouse off the video) to see valid=False
              and the history continue across the gap.

Try:
    python ex03_kinematics.py --offline
    python ex03_kinematics.py --source mouse
    python ex03_kinematics.py --source synthetic:circle
"""

import math

import numpy as np
from PyQt6 import QtCore, QtGui

import common
from phonotaxis.kinematics import Kinematics


# ---------------------------------------------------------------------------
# Offline: the module alone
# ---------------------------------------------------------------------------

def offline(args):
    speed = 300.0                     # px/s, true speed along the circle
    radius = 120.0
    fps = 210.0
    rng = np.random.default_rng(1)
    # Irregular frame intervals: nominal 4.76 ms, actual 4.0-5.6 ms, one frame dropped
    intervals = rng.uniform(4.0e-3, 5.6e-3, size=400)
    t = np.concatenate([[0.0], np.cumsum(intervals)])
    frame_ids = np.arange(len(t))
    keep = frame_ids != 200                              # frame 200 never arrives
    t, frame_ids = t[keep], frame_ids[keep]
    angle = speed * t / radius
    x = 320 + radius * np.cos(angle)
    y = 240 + radius * np.sin(angle)

    print(f'True speed {speed:.0f} px/s on a circle of radius {radius:.0f} px; '
          f'frame intervals {intervals.min()*1e3:.1f}-{intervals.max()*1e3:.1f} ms '
          f'(nominal {1e3/fps:.2f} ms); frame 200 dropped.\n')
    results = {}
    for mode in ('timestamp', 'nominal'):
        kin = Kinematics(smoothing_window=args.smoothing, dt_mode=mode, fps=fps)
        obs = [kin.observe(int(f), int(ti * 1e9), xi, yi, orientation=ai + math.pi / 2)
               for f, ti, xi, yi, ai in zip(frame_ids, t, x, y, angle)]
        v = np.array([o.velocity for o in obs[args.smoothing + 1:]])   # after the window fills
        err = np.abs(v - speed) / speed * 100
        results[mode] = float(err.mean())
        print(f"dt_mode='{mode}':  velocity {v.mean():6.1f} px/s (SD {v.std():5.1f}),  "
              f"mean error {err.mean():5.2f} %,  max {err.max():5.1f} %")
        o = obs[200]
        print(f'   Observation after the dropped frame: frame_id={o.frame_id} dt={o.dt*1e3:.2f} ms '
              f'velocity={o.velocity:.1f} heading={math.degrees(o.heading):.1f} deg '
              f'angular_velocity={o.angular_velocity:.2f} rad/s valid={o.valid}')
    print('\nWith measured capture times the speed is right whatever the interval; '
          'with nominal timing every irregular interval becomes a speed error.')
    common.report(offline=True, error_timestamp_pct=results['timestamp'],
                  error_nominal_pct=results['nominal'])


# ---------------------------------------------------------------------------
# Live
# ---------------------------------------------------------------------------

class KinematicsExample(common.ExampleWindow):
    def __init__(self, args):
        vt = common.make_video_thread(args)
        vt.set_kinematics(smoothing_window=args.smoothing)
        super().__init__('Example 3: kinematics -> Observation', args, vt,
                         intro='Input: centroid + capture time per frame.  Output: Observation '
                               '(velocity, heading, angular velocity, dt, valid).')
        self.smoothing = args.smoothing
        self.n_obs = 0
        self.n_valid = 0
        self.velocities = []
        self.key('n', "switch dt_mode (timestamp/nominal)", self.toggle_mode)
        self.key('+', 'more smoothing', lambda: self.set_smoothing(self.smoothing + 2))
        self.key('-', 'less smoothing', lambda: self.set_smoothing(max(1, self.smoothing - 2)))
        self.key('r', 'reset the history', lambda: vt.set_kinematics(reset=True))
        self.video_widget.add_overlay(self.draw_arrow)
        # Every Observation is published on video_thread.observations; for the
        # display the newest one (from the newest processed frame) is enough.
        self.every(100, self.update_display)
        self.start()

    def toggle_mode(self):
        mode = 'nominal' if self.video_thread.kinematics.dt_mode == 'timestamp' else 'timestamp'
        self.video_thread.set_kinematics(dt_mode=mode)
        self.log(f"dt_mode = '{mode}'")

    def set_smoothing(self, n):
        self.smoothing = n
        self.video_thread.set_kinematics(smoothing_window=n)
        self.log(f'smoothing window = {n} samples')

    def latest_obs(self):
        item = self.video_thread.chain.last_packet.read()
        return None if item is None else item.value.get('kinematics')

    def draw_arrow(self, painter, sx, sy):
        o = self.latest_obs()
        if o is None or not o.valid:
            return
        length = min(o.velocity * 0.3, 200.0)
        x0, y0 = o.x * sx, o.y * sy
        x1, y1 = x0 + length * math.cos(o.heading) * sx, y0 + length * math.sin(o.heading) * sy
        painter.setPen(QtGui.QPen(QtGui.QColor(30, 120, 255), 4))
        painter.drawLine(QtCore.QPointF(x0, y0), QtCore.QPointF(x1, y1))
        painter.drawEllipse(QtCore.QPointF(x1, y1), 5, 5)

    def update_display(self):
        o = self.latest_obs()
        if o is None:
            return
        self.n_obs += 1
        if o.valid:
            self.n_valid += 1
            self.velocities.append(o.velocity)
        k = self.video_thread.kinematics
        self.set_status(
            f'Observation (newest frame)\n'
            f'  frame_id          {o.frame_id}\n'
            f'  t_capture_s       {o.t_capture_s:.4f}\n'
            f'  valid             {o.valid}\n'
            f'  x, y              {o.x:7.1f} {o.y:7.1f}\n'
            f'  orientation       {math.degrees(o.orientation):7.1f} deg\n'
            f'  velocity          {o.velocity:7.1f} px/s\n'
            f'  heading           {math.degrees(o.heading):7.1f} deg\n'
            f'  angular_velocity  {o.angular_velocity:7.2f} rad/s\n'
            f'  dt                {o.dt * 1e3:7.2f} ms\n\n'
            f"dt_mode '{k.dt_mode}'   smoothing {k.smoothing_window} samples")

    def finish(self):
        log = self.video_thread.frame_log.arrays()
        v = log.get('kinematics.velocity', np.array([]))
        valid = log.get('kinematics.valid', np.array([]))
        common.report(offline=False, frames=len(log['frame_id']),
                      valid_fraction=float(np.mean(valid)) if len(valid) else 0.0,
                      mean_velocity=float(np.nanmean(v[valid.astype(bool)])) if valid.any() else None,
                      dt_mode=self.video_thread.kinematics.dt_mode)


if __name__ == '__main__':
    p = common.parser(__doc__)
    p.add_argument('--offline', action='store_true', help='run the module on a known path, no video')
    p.add_argument('--smoothing', type=int, default=None,
                   help='smoothing window (samples); default 1 offline (the raw estimate), 5 live')
    args = p.parse_args()
    if args.smoothing is None:
        args.smoothing = 1 if args.offline else 5
    if args.offline:
        offline(args)
    else:
        common.run(lambda: KinematicsExample(args))
