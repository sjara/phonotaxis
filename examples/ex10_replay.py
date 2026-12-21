"""
Example 10 - Replay: a recording -> the same pipeline, deterministic.

Module:  ReplaySource + VideoThread(replay=True).
Input:   a recorded video and its sidecar (.frames.csv).
Output:  the same pipeline outputs as live (frame log, Observations, events),
         with every frame keeping its original frame_id and capture time
         (t_capture_source = 3, SIDECAR).  Every frame is processed, in
         order, as fast as possible; two replays give identical results.

No window.  Without --video, it first records a short session from the
simulated camera (every frame, zones evaluated live), then:
  1. replays it twice with a ZoneDetector,
  2. checks that frame_ids and capture times match the sidecar,
  3. checks that both replays give the same events,
  4. compares the replayed events with the live ones (video compression can
     move the centroid by a pixel, so an edge may shift by a frame).

Use it to re-run detectors or task logic offline on real sessions, e.g. to
try new thresholds on yesterday's video.

Try:
    python ex10_replay.py
    python ex10_replay.py --video /data/subject/session.mp4
"""

import argparse
import os
import sys
import tempfile
import time

import numpy as np
from PyQt6 import QtCore

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from common import report  # noqa: E402
from phonotaxis.detectors import ZoneDetector  # noqa: E402
from phonotaxis.simsources import SimulatedCamera  # noqa: E402
from phonotaxis.videomodule import VideoThread  # noqa: E402
from phonotaxis.videosource import ReplaySource  # noqa: E402
from phonotaxis.timing import CaptureClock  # noqa: E402

ZONES = {'A': ('circular', (544, 240, 50)), 'B': ('rectangular', (50, 180, 150, 300))}


def record(path, seconds, fps):
    """Record a session from the simulated camera, with zones evaluated live."""
    vt = VideoThread(SimulatedCamera(fps=fps, motion='figure8'), tracking=True)
    vt.add_module(ZoneDetector(ZONES))
    vt.start()
    time.sleep(0.5)
    vt.start_recording(path, fps=fps, encoder='libx264')
    time.sleep(seconds)
    vt.stop_recording()
    time.sleep(0.5)
    vt.stop()
    time.sleep(0.3)                              # the recorder finalises the file
    return [(e.name, e.frame_id) for e in vt.events.events()]


def replay(path):
    vt = VideoThread(ReplaySource(path), tracking=True, replay=True)
    vt.add_module(ZoneDetector(ZONES))
    t0 = time.perf_counter()
    vt.start()
    vt.wait()                                    # a replay ends by itself
    return vt, time.perf_counter() - t0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--video', default=None, help='a recording with its .frames.csv (default: record one)')
    p.add_argument('--seconds', type=float, default=4.0, help='length of the recording made without --video')
    p.add_argument('--fps', type=float, default=210.0)
    args = p.parse_args()
    app = QtCore.QCoreApplication(sys.argv[:1])     # noqa: F841  (QThreads need an application)

    live_events = None
    path = args.video
    if path is None:
        path = os.path.join(tempfile.mkdtemp(prefix='phonotaxis_replay_'), 'session.mp4')
        print(f'recording {args.seconds:.0f} s from the simulated camera to {path} ...')
        live_events = record(path, args.seconds, args.fps)

    src = ReplaySource(path)
    if src.sidecar is None:
        print('no sidecar: frames get FILE capture times, not the original ones')
    vt1, dt1 = replay(path)
    vt2, _ = replay(path)
    log = vt1.frame_log.arrays()
    n = len(log['frame_id'])
    print(f'replayed {n} frames in {dt1:.2f} s ({n / dt1:.0f} frames/s)')

    result = {'frames': n}
    if src.sidecar is not None:
        same_ids = np.array_equal(log['frame_id'], src.sidecar['frame_id'][:n])
        same_t = np.array_equal(log['t_capture_ns'], src.sidecar['t_capture_ns'][:n])
        sources = sorted(int(c) for c in np.unique(log['t_capture_source']))
        print(f'frame_id as recorded: {same_ids};  t_capture_ns as recorded: {same_t};  '
              f'clock {[CaptureClock(c).name for c in sources]}')
        result.update(ids_match=bool(same_ids), times_match=bool(same_t), clock_sources=sources)

    ev1 = [(e.name, e.frame_id) for e in vt1.events.events()]
    ev2 = [(e.name, e.frame_id) for e in vt2.events.events()]
    print(f'replay 1 events: {ev1}')
    print(f'two replays identical: {ev1 == ev2}')
    result.update(events=len(ev1), replays_identical=ev1 == ev2)
    if live_events is not None:
        first, last = int(log['frame_id'][0]), int(log['frame_id'][-1])
        live = [e for e in live_events if first <= e[1] <= last]
        within_1 = sum(any(n == m and abs(f - g) <= 1 for m, g in ev1) for n, f in live)
        print(f'live events in the recorded frames: {live}')
        print(f'{within_1} of {len(live)} live events found in the replay within one frame')
        result.update(live_events=len(live), live_matched=within_1)
    report(**result)


if __name__ == '__main__':
    main()
