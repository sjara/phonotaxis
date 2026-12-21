"""
Example 2 - The main chain: writing an inline module.

Module:  RoiBrightness, a small Module written here, added with
         video_thread.add_module() after the tracker and the kinematics.
Input:   the FramePacket of each frame (packet.frame.image, frame_id,
         t_capture_ns, and the outputs of earlier modules).
Output:  {'mean': ..., 'dark': ...} for every frame; its log_fields are saved
         in the frame log as 'roi_brightness.mean'; its step time as
         'dur_us.roi_brightness'.

The main chain runs its modules in order on one thread, times each step,
and warns when a frame takes longer than 70% of the frame interval (p99).
Parameter changes (video_thread.update_module) are applied between frames.

What to look for:
  * the status panel lists the mean time of every step;
  * press [+] a few times to make the module slower (it sleeps): at 210 fps
    the budget is 3.3 ms, so around 3 ms you get a budget warning, and above
    4.8 ms the chain falls behind and skips frames (counted, never queued);
  * the ROI turns green while the dark blob is inside it; [m] moves the ROI.

Try:
    python ex02_main_chain_module.py --source synthetic
    python ex02_main_chain_module.py --source mouse --fps 210
"""

import time

import numpy as np
from PyQt6 import QtCore, QtGui

import common
from phonotaxis.pipeline import Module


class RoiBrightness(Module):
    """Mean grey level inside a rectangle; 'dark' if below a level."""

    name = 'roi_brightness'

    def __init__(self, roi=(220, 140, 420, 340), dark_level=190.0, extra_ms=0.0):
        self.roi = tuple(roi)              # x1, y1, x2, y2
        self.dark_level = dark_level
        self.extra_ms = extra_ms           # artificial extra work, to show the budget

    def update(self, roi=None, extra_ms=None):
        if roi is not None:
            self.roi = tuple(roi)
        if extra_ms is not None:
            self.extra_ms = float(extra_ms)

    def step(self, packet):
        x1, y1, x2, y2 = self.roi
        mean = float(packet.frame.image[y1:y2, x1:x2].mean())
        if self.extra_ms > 0:
            time.sleep(self.extra_ms / 1000.0)
        return {'mean': mean, 'dark': mean < self.dark_level}

    def log_fields(self, out):
        return {'mean': out['mean'], 'dark': out['dark']}


ROIS = [(220, 140, 420, 340), (444, 190, 644, 290), (40, 190, 200, 290)]


class MainChainExample(common.ExampleWindow):
    def __init__(self, args):
        vt = common.make_video_thread(args)
        self.module = RoiBrightness(roi=ROIS[0])
        vt.add_module(self.module)          # runs after tracker -> kinematics, on every frame
        super().__init__('Example 2: an inline module in the main chain', args, vt,
                         intro='Input: FramePacket (image + earlier outputs).  '
                               'Output: {mean, dark} per frame, logged and timed.')
        self.extra_ms = 0.0
        self.roi_index = 0
        self.key('+', 'module 0.5 ms slower', lambda: self.set_extra(self.extra_ms + 0.5))
        self.key('-', 'module 0.5 ms faster', lambda: self.set_extra(max(0.0, self.extra_ms - 0.5)))
        self.key('m', 'move the ROI', self.move_roi)
        self.video_widget.add_overlay(self.draw_roi)
        self.every(1000, self.update_stats)
        if args.extra_ms:
            self.set_extra(args.extra_ms)
        self.start()

    def set_extra(self, ms):
        self.extra_ms = ms
        self.video_thread.update_module('roi_brightness', extra_ms=ms)   # applied between frames
        self.log(f'extra work: {ms:.1f} ms per frame')

    def move_roi(self):
        self.roi_index = (self.roi_index + 1) % len(ROIS)
        self.video_thread.update_module('roi_brightness', roi=ROIS[self.roi_index])

    def latest_result(self):
        item = self.video_thread.chain.last_packet.read()
        return None if item is None else item.value.get('roi_brightness')

    def draw_roi(self, painter, sx, sy):
        x1, y1, x2, y2 = self.module.roi
        out = self.latest_result()
        color = QtGui.QColor(60, 200, 60) if out and out['dark'] else QtGui.QColor(200, 200, 60)
        painter.setPen(QtGui.QPen(color, 3))
        painter.drawRect(QtCore.QRectF(x1 * sx, y1 * sy, (x2 - x1) * sx, (y2 - y1) * sy))

    def update_stats(self):
        chain = self.video_thread.chain
        steps = chain.step_summary()
        budget_ms = (1000.0 / chain.fps * chain.budget_fraction) if chain.fps else float('nan')
        out = self.latest_result() or {}
        lines = ['mean step time (ms, last 1000 frames)']
        lines += [f'  {name:16s} {ms:7.3f}' for name, ms in steps.items()]
        lines += [f'  {"total":16s} {sum(steps.values()):7.3f}   budget {budget_ms:.2f}',
                  '',
                  f'frames processed     {len(self.video_thread.frame_log)}',
                  f'frames skipped       {chain.skipped}',
                  f'budget warnings      {chain.budget_exceeded}',
                  '',
                  f'roi_brightness: mean {out.get("mean", float("nan")):6.1f}  dark {out.get("dark")}']
        self.set_status('\n'.join(lines))

    def finish(self):
        log = self.video_thread.frame_log.arrays()
        chain = self.video_thread.chain
        cols = sorted(c for c in log if 'roi_brightness' in c)
        self.log(f'frame log columns of the module: {cols}')
        common.report(frames=len(log['frame_id']), columns=cols,
                      mean_step_ms={k: v for k, v in chain.step_summary().items()},
                      skipped=chain.skipped, budget_warnings=chain.budget_exceeded,
                      dark_fraction=float(np.mean(log['roi_brightness.dark'])) if cols else None,
                      params_changed=int(np.nansum(log.get('params_changed', np.array([0])))))


if __name__ == '__main__':
    p = common.parser(__doc__)
    p.add_argument('--extra-ms', type=float, default=0.0, help='start with this much extra work per frame')
    args = p.parse_args()
    common.run(lambda: MainChainExample(args))
