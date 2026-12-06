#!/usr/bin/env python3
"""
Replay a recorded video through the main chain, headless, and write its frame log.

Every frame is processed, in order, as fast as possible.  If the video has a
sidecar (``<video>.frames.csv``, written by the recorder) the original
frame_ids and capture times are reused, so the log lines up with the live
session's.  With ``--log`` the latest-value pairings recorded in a previous
frame log are reproduced exactly.

Use it to debug a session offline, to compare two versions of a module on the
same data, or as a regression check (two replays must give identical logs).

Examples:
    python devel/replay_session.py session.mp4 --threshold 60 --out replay.h5
    python devel/replay_session.py session.mp4 --log live_session.h5 --out replay.h5
"""

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import h5py  # noqa: E402
import numpy as np  # noqa: E402
from PyQt6.QtCore import QCoreApplication  # noqa: E402

from phonotaxis.pipeline import merge_plan_from_log  # noqa: E402
from phonotaxis.videomodule import VideoThread  # noqa: E402
from phonotaxis.videosource import ReplaySource  # noqa: E402


def replay(video, threshold=128, minarea=4000, mask=None, merge_plan=None, mode='grayscale'):
    """Run the replay; returns the finished VideoThread (its frame_log holds the results)."""
    vt = VideoThread(ReplaySource(video), tracking=True, replay=True, mode=mode,
                     merge_plan=merge_plan, display_fps=10)
    vt.set_threshold(threshold)
    vt.set_minarea(minarea)
    if mask is not None:
        (vt.set_circular_mask if len(mask) == 3 else vt.set_rectangular_mask)(mask)
    vt.start()
    vt.wait()
    return vt


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('video')
    p.add_argument('--threshold', type=int, default=128)
    p.add_argument('--minarea', type=int, default=4000)
    p.add_argument('--mask', type=str, default=None, help='cx,cy,r or x1,y1,x2,y2')
    p.add_argument('--log', type=str, default=None,
                   help='Frame log (.h5 with /videoTracking/frameLog) whose merge pairings to reproduce')
    p.add_argument('--out', type=str, default=None, help='Output .h5 (default: <video>.replay.h5)')
    args = p.parse_args()

    app = QCoreApplication(sys.argv)  # noqa: F841 (Qt objects need an application)
    plan = None
    if args.log:
        with h5py.File(args.log, 'r') as f:
            g = f['videoTracking/frameLog']
            plan = merge_plan_from_log({k: g[k][:] for k in g.keys() if isinstance(g[k], h5py.Dataset)})
    mask = [int(v) for v in args.mask.split(',')] if args.mask else None

    t0 = time.time()
    vt = replay(args.video, args.threshold, args.minarea, mask, plan)
    n = len(vt.frame_log)
    print(f"Replayed {n} frames in {time.time() - t0:.1f} s "
          f"(clock: {'sidecar' if vt.video_source.sidecar is not None else 'file'})")
    dur = vt.frame_log.array('dur_us.contour_tracker')
    if len(dur):
        print(f"  tracker step: mean {np.nanmean(dur) / 1000:.3f} ms, p99 {np.nanpercentile(dur, 99) / 1000:.3f} ms")
    if vt.frame_log.errors:
        print(f"  {len(vt.frame_log.errors)} frames with errors, first: {vt.frame_log.errors[0]}")

    out = args.out or os.path.splitext(args.video)[0] + '.replay.h5'
    with h5py.File(out, 'w') as f:
        vt.append_to_file(f)
    print(f"Frame log written to {out}")


if __name__ == '__main__':
    main()
