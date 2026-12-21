"""
Example 9 - Recording: raw frames -> video files with a frame sidecar.

Modules: RecordWorker (the default recorder of VideoThread and an extra one
         added with add_recorder), with frame selection (EveryNth) and a
         transform (CropTransform).
Input:   the raw captured frames (before any processing).
Output:  two video files, each with a sidecar <video>.frames.csv: one row per
         written frame with its frame_id, camera_frame_id, t_capture_ns,
         t_capture_source, t_arrival_ns, hw_timestamp_ns, wall_time (and the
         crop box for the crop video).

  * full.mp4: the whole image, only frames with frame_id % N == 0 (--every N;
    e.g. 30 fps from a 210 fps camera).  Selection is by frame_id, so a drop
    does not shift the grid.
  * crop.mp4: every frame, cropped to a fixed size (--crop) around the last
    tracked centroid (video_thread.tracker_center), updated every N frames.

--track-fps F runs the tracking (the main chain) at about F fps instead of
the camera rate (video_thread.set_tracking_fps): it processes every k-th
frame, k = round(camera fps / F).  The recorders still get every frame.
Each frame is cropped around the centroid of the newest tracked frame at or
before it (tracker_center keeps the recent ones by frame, so this holds even
while the recorder runs behind); with --track-fps that is about k-1 frames
old or less (sidecar column crop_center_frame_id).  This is the locomotion
paradigm's setup: tracking at ~60-70 fps, a 480x480 crop at 210 fps.

Recording starts with the example and stops after --duration seconds
(default 5); then the sidecars are read back and summarised.  Needs ffmpeg
(h264_nvenc if available, else libx264).

Try:
    python ex09_recording.py --source synthetic --duration 5
    python ex09_recording.py --source aravis:0 --fps 210 --every 7 --out /data/test
    python ex09_recording.py --source synthetic --fps 210 --track-fps 60 --crop 480
"""

import csv
import os
import tempfile

import numpy as np
from PyQt6 import QtCore

import common
from phonotaxis.videoworkers import (FALLBACK_ENCODER, CropTransform, EveryNth, encoder_available,
                                     encoder_checked, prewarm_encoder)


def read_sidecar(video_path):
    path = os.path.splitext(video_path)[0] + '.frames.csv'
    if not os.path.exists(path):
        return None
    with open(path, newline='') as f:
        rows = list(csv.DictReader(f))
    return {k: np.array([r[k] for r in rows]) for k in (rows[0].keys() if rows else [])}


class RecordingExample(common.ExampleWindow):
    def __init__(self, args):
        if not args.duration:
            args.duration = 5.0
        vt = common.make_video_thread(args)
        if args.track_fps:
            vt.set_tracking_fps(args.track_fps)
        self.out_dir = args.out or tempfile.mkdtemp(prefix='phonotaxis_rec_')
        os.makedirs(self.out_dir, exist_ok=True)
        self.full_path = os.path.join(self.out_dir, 'full.mp4')
        self.crop_path = os.path.join(self.out_dir, 'crop.mp4')
        # The default recorder writes every Nth frame; an extra recorder writes crops
        vt.record_worker.select = EveryNth(args.every)
        self.crop = vt.add_recorder('crop', transform=CropTransform(args.crop, vt.tracker_center,
                                                                    update_every=args.every))
        recording_s = args.duration
        args.duration = 0                         # the window closes itself after finalising
        super().__init__('Example 9: recording with frame selection and crop', args, vt,
                         intro='Input: raw frames.  Output: full.mp4 (every Nth frame) and '
                               'crop.mp4 (every frame, cropped), each with a .frames.csv sidecar.')
        self.start()
        self.recording_s = recording_s
        prewarm_encoder(args.encoder)          # the recorders test h264_nvenc; also test this one
        self.wait_for_encoder()

    def wait_for_encoder(self):
        """Start once the encoder test is done (it runs in the background from
        the moment the recorders are created; in a paradigm it is long done when
        a session starts).  Until then the first frames of a file would wait in
        the recorder's queue."""
        enc = self.args.encoder
        # Tested, and either usable or its fallback tested too (both cached: instant).
        ready = encoder_checked(enc) and (encoder_available(enc) or encoder_checked(FALLBACK_ENCODER))
        if not ready:
            QtCore.QTimer.singleShot(50, self.wait_for_encoder)
            return
        QtCore.QTimer.singleShot(300, self.start_recording)
        QtCore.QTimer.singleShot(int(300 + self.recording_s * 1000), self.stop_recording)

    def start_recording(self):
        fps = self.video_thread.fps or self.args.fps or 30.0
        self.video_thread.start_recording(self.full_path, fps=fps / self.args.every, encoder=self.args.encoder)
        self.crop.start_recording(self.crop_path, fps=fps, encoder=self.args.encoder)
        self.log(f'recording to {self.out_dir} (camera {fps:.0f} fps; full at {fps / self.args.every:.1f} fps; '
                 f'tracking every {self.video_thread.process_every} frame(s), '
                 f'{self.video_thread.tracking_fps or 0:.1f} fps)')

    def stop_recording(self):
        self.video_thread.stop_recording()
        self.crop.stop_recording()
        self.log('stopped; waiting for the files to be finalised...')
        QtCore.QTimer.singleShot(1500, self.close)

    def finish(self):
        result = {'out_dir': self.out_dir}
        for name, path in (('full', self.full_path), ('crop', self.crop_path)):
            sc = read_sidecar(path)
            if sc is None or 'frame_id' not in sc:
                self.log(f'{name}: no sidecar')
                result[name] = None
                continue
            fid = sc['frame_id'].astype(int)
            gaps = np.diff(fid)
            info = {'frames': len(fid), 'first_ids': fid[:5].tolist(),
                    'id_steps': sorted(set(gaps.tolist())), 'bytes': os.path.getsize(path)}
            if 'crop_w' in sc:
                info['crop_size'] = sorted(set(zip(sc['crop_w'].astype(int).tolist(),
                                                   sc['crop_h'].astype(int).tolist())))
                info['crop_x_range'] = [int(sc['crop_x'].astype(int).min()), int(sc['crop_x'].astype(int).max())]
            self.log(f'{name}: {info}')
            result[name] = info
        d = self.video_thread.drop_counts()
        result['drops'] = {'recorder': d['recorder'], 'recorders': d['recorders']}
        tracked = self.video_thread.frame_log.array('frame_id')
        result['tracking'] = {'process_every': self.video_thread.process_every,
                              'tracked_frames': len(tracked),
                              'tracked_on_grid': bool((tracked % self.video_thread.process_every == 0).all())}
        common.report(**result)


if __name__ == '__main__':
    p = common.parser(__doc__)
    p.add_argument('--every', type=int, default=7, help='full video: keep frame_id % N == 0')
    p.add_argument('--crop', type=int, default=240, help='crop size (px, square)')
    p.add_argument('--track-fps', type=float, default=None,
                   help='run tracking at about this rate (default: every camera frame)')
    p.add_argument('--out', default=None, help='output folder (default: a new temporary folder)')
    p.add_argument('--encoder', default='h264_nvenc', help='ffmpeg encoder (falls back to libx264)')
    args = p.parse_args()
    common.run(lambda: RecordingExample(args))
