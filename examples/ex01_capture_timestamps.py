"""
Example 1 - Capture: frame IDs, capture time and drops.

Module:  the capture worker and its VideoSource (inside VideoThread).
Input:   a camera, file or simulated camera (--source).
Output:  frames numbered 0, 1, 2, ... (frame_id), each with a capture time
         (t_capture_ns, perf_counter clock) and where that time came from
         (t_capture_source): 0 CAMERA (hardware timestamp), 1 HOST (arrival
         time), 2 FILE, 3 SIDECAR.  Plus drop counters.

Tracking is off here: this is only the capture stage.

What to look for (status panel, updated every second):
  * a camera with hardware timestamps (aravis:0, or the simulated cameras
    'mouse' and 'synthetic'): source CAMERA, and the frame interval from
    t_capture is far steadier (smaller SD) than from arrival times;
  * a webcam (cv2:0) or 'synthetic-host': source HOST, both SDs equal;
  * drops: 'camera' counts gaps in the camera's frame counter; try
    --drop-every 50 with a simulated camera (with 'synthetic-host' the same
    drops are invisible: a webcam has no frame counter).  Intervals are per
    camera frame, so drops do not inflate them;
  * frame rate: 'reported' is what the camera said when it opened, 'measured'
    what it delivers (from the capture times), and VideoThread.fps, which the
    pipeline uses (time budget, recording rate), follows the measured rate.
    A FLIR camera asked for 210 fps with a 20 ms exposure delivers 50; try
    --fps 50 --report-fps 210 with a simulated camera: a warning is logged.

Try:
    python ex01_capture_timestamps.py --source synthetic --fps 210
    python ex01_capture_timestamps.py --source synthetic-host
    python ex01_capture_timestamps.py --source cv2:0
    python ex01_capture_timestamps.py --source aravis:0 --fps 210
    python ex01_capture_timestamps.py --source synthetic --fps 50 --report-fps 210
"""

import numpy as np

import common
from phonotaxis.timing import CaptureClock


def intervals_ms(log, sel):
    """
    Frame intervals (ms) from capture times and from arrival times.

    When the camera numbers its frames, each difference is divided by the
    number of camera frames it spans, so a dropped frame does not show up as
    a doubled interval (drops are counted separately).
    """
    tc = np.diff(log['t_capture_ns'][sel]).astype(float)
    ta = np.diff(log['t_arrival_ns'][sel]).astype(float)
    cam = log['camera_frame_id'][sel]
    if len(cam) > 1 and (cam >= 0).all():
        steps = np.maximum(np.diff(cam), 1)
        tc, ta = tc / steps, ta / steps
    return tc / 1e6, ta / 1e6


class CaptureExample(common.ExampleWindow):
    def __init__(self, args):
        vt = common.make_video_thread(args, tracking=False)
        if args.drop_every and hasattr(vt.video_source, 'drop_every'):
            vt.video_source.drop_every = args.drop_every
        if args.report_fps and hasattr(vt.video_source, 'reported_fps'):
            vt.video_source.reported_fps = args.report_fps
        super().__init__('Example 1: capture, frame IDs and capture time', args, vt,
                         intro='Input: camera.  Output: frame_id, t_capture_ns, '
                               't_capture_source per frame, and drop counters.')
        self._last_n = 0
        vt.fps_measured.connect(lambda measured, reported: self.log(
            f'WARNING: the camera delivers {measured:.1f} fps but reported {reported:.1f}; '
            f'the pipeline now uses {measured:.1f}'))
        self.every(1000, self.update_stats)
        self.start()

    def update_stats(self):
        log = self.video_thread.frame_log.arrays()
        n = len(log.get('frame_id', ()))
        new = slice(max(self._last_n - 1, 0), n)       # include the previous frame for diffs
        self._last_n = n
        if n < 3:
            self.set_status('waiting for frames...')
            return
        fid = log['frame_id'][new]
        tc, ta = intervals_ms(log, new)
        src = log['t_capture_source'][new]
        names = {int(c): CaptureClock(int(c)).name for c in np.unique(src) if c >= 0}
        span_s = (log['t_capture_ns'][new][-1] - log['t_capture_ns'][new][0]) / 1e9
        d = self.video_thread.drop_counts()
        text = (f'frames so far      {n}\n'
                f'last frame_id      {fid[-1]}\n'
                f'rate (last second) {len(tc) / span_s if span_s > 0 else 0:7.1f} fps\n'
                f'fps reported {self.video_thread.reported_fps or 0:.1f}   measured '
                f'{self.video_thread.capture_worker.measured_fps:.1f}   in use {self.video_thread.fps or 0:.1f}\n'
                f'clock source       {", ".join(names.values())}\n\n'
                f'frame interval (ms)      mean     SD      min     max\n'
                f'  from t_capture      {tc.mean():7.3f} {tc.std():7.4f} {tc.min():7.3f} {tc.max():7.3f}\n'
                f'  from arrival time   {ta.mean():7.3f} {ta.std():7.4f} {ta.min():7.3f} {ta.max():7.3f}\n\n'
                f'drops: camera {d["camera"]}   main chain skipped {d["main_chain"]}\n'
                f'       recorder {d["recorder"]}   frame log {d["frame_log"]}')
        self.set_status(text)
        self.log(f'{self.elapsed():5.1f}s  {len(tc):4d} frames  interval SD t_capture {tc.std():.4f} ms, '
                 f'arrival {ta.std():.4f} ms  [{", ".join(names.values())}]  camera drops {d["camera"]}')

    def finish(self):
        log = self.video_thread.frame_log.arrays()
        tc, ta = intervals_ms(log, slice(None))
        src = log['t_capture_source']
        d = self.video_thread.drop_counts()
        common.report(frames=len(log['frame_id']),
                      fps=float(1e3 / tc.mean()) if len(tc) else 0.0,
                      interval_sd_capture_ms=float(tc.std()) if len(tc) else None,
                      interval_sd_arrival_ms=float(ta.std()) if len(ta) else None,
                      clock_sources=sorted(int(c) for c in np.unique(src)),
                      camera_drops=d['camera'], chain_skipped=d['main_chain'],
                      reported_fps=self.video_thread.reported_fps,
                      measured_fps=self.video_thread.capture_worker.measured_fps,
                      fps_in_use=self.video_thread.fps)


if __name__ == '__main__':
    p = common.parser(__doc__)
    p.add_argument('--drop-every', type=int, default=0,
                   help='simulated cameras: skip one frame in every N (shows the camera drop counter)')
    p.add_argument('--report-fps', type=float, default=None,
                   help='simulated cameras: report this rate while delivering --fps '
                        '(like a FLIR camera limited by its exposure time)')
    args = p.parse_args()
    common.run(lambda: CaptureExample(args))
