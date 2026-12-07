#!/usr/bin/env python3
"""
Report the quality of a camera's capture timestamps.

For one camera this prints:
  * which capture clock its frames get (CAMERA = hardware timestamp,
    HOST = arrival time) and how many hardware timestamps were rejected;
  * the jitter of the frame interval measured with t_capture, with the raw
    hardware timestamps and with the host arrival times, against 1/fps;
  * the transfer delay (arrival - t_capture) and camera-level drops.

Use it on each rig camera, with each driver, to decide whether HOST
timestamps need smoothing and whether chunk data must be enabled.

Examples:
    python devel/devel_timestamp_quality.py --source aravis:0 --duration 10
    python devel/devel_timestamp_quality.py --source pyspin:0 --fps 210
    python devel/devel_timestamp_quality.py --source cv2:0
"""

import argparse
import os
import sys
import threading
import time
import warnings

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from devel_sources import open_source  # noqa: E402

from phonotaxis.resultbus import ResultBus  # noqa: E402
from phonotaxis.timing import CaptureClock  # noqa: E402
from phonotaxis.videoworkers import CaptureWorker  # noqa: E402


def stats(name, v_ms, ref_ms=None):
    v = np.asarray(v_ms, dtype=float)
    v = v[np.isfinite(v)]
    if len(v) == 0:
        print(f"  {name:34s} (no data)")
        return
    extra = f"  |err| p99 {np.percentile(np.abs(v - ref_ms), 99):7.3f}" if ref_ms else ''
    print(f"  {name:34s} mean {v.mean():8.3f}  sd {v.std():7.3f}  "
          f"min {v.min():8.3f}  max {v.max():8.3f}{extra}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--source', required=True, help='cv2:N, file:PATH, aravis:N, pyspin:N, synthetic, mouse (phonotaxis/sources.py)')
    p.add_argument('--duration', type=float, default=10.0)
    p.add_argument('--fps', type=float, default=None, help='Set the camera frame rate first')
    args = p.parse_args()

    source = open_source(args.source)
    if args.fps:
        source.set_fps(args.fps)
    bus = ResultBus()
    sub = bus.subscribe('capture', maxsize=int(1000 * args.duration))
    cap = CaptureWorker(source, bus, host_offset_ms=0)
    t = threading.Thread(target=cap.run, daemon=True)
    with warnings.catch_warnings(record=True) as warns:
        warnings.simplefilter('always')
        t.start()
        if not cap.ready_event.wait(10) or cap.error_message:
            sys.exit(f"Could not open {args.source}: {cap.error_message}")
        time.sleep(args.duration)
        cap.stop()
        t.join(3)

    msgs = []
    while not sub.empty():
        msgs.append(sub.get_nowait())
    if not msgs:
        sys.exit('No frames received.')

    meta = [m.meta for m in msgs]
    src = np.array([m['t_capture_source'] for m in meta])
    t_cap = np.array([m['t_capture_ns'] for m in meta], dtype=np.int64)
    t_arr = np.array([m['t_arrival_ns'] for m in meta], dtype=np.int64)
    hw = np.array([np.nan if m['hw_timestamp_ns'] is None else m['hw_timestamp_ns'] for m in meta])
    fps = cap.fps or 0
    period_ms = 1000.0 / fps if fps else None

    print(f"\nSource {args.source} ({type(source).__name__}); reported fps {fps:.2f}; "
          f"{len(msgs)} frames in {args.duration:.1f} s ({len(msgs) / args.duration:.2f} fps measured)")
    print(f"  provides_hw_timestamps={getattr(source, 'provides_hw_timestamps', False)}  "
          f"provides_frame_ids={getattr(source, 'provides_frame_ids', False)}")
    for c in CaptureClock:
        n = int(np.sum(src == int(c)))
        if n:
            print(f"  t_capture_source {c.name:8s} {n} frames")
    print(f"  rejected hardware timestamps: {cap.clock.invalid_hw_count}")
    for w in warns:
        print(f"  warning: {w.message}")
    drops = cap.camera_drops
    print(f"  camera-level drops: {drops.dropped if drops.known else 'unknown (no camera frame ids)'}")

    print("\nFrame interval (ms):")
    stats('from t_capture', np.diff(t_cap) / 1e6, period_ms)
    if np.isfinite(hw).sum() > 1:
        stats('from raw hardware timestamps', np.diff(hw) / 1e6, period_ms)
    stats('from host arrival times', np.diff(t_arr) / 1e6, period_ms)
    print("\nTransfer delay, arrival - t_capture (ms; CAMERA frames: relative to the minimum):")
    stats('arrival - t_capture', (t_arr - t_cap) / 1e6)
    print("\nIf 'from raw hardware timestamps' shows a fluctuating interval, the camera's"
          "\nframe interval itself fluctuates: use dt_mode='timestamp' (the default).")


if __name__ == '__main__':
    main()
