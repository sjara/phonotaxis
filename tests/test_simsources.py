"""Tests for emulation: simulated cameras, source specs, the null sound stream, mouse input."""
import time

import numpy as np
import pytest

from phonotaxis import sources
from phonotaxis.simsources import SimulatedCamera
from phonotaxis.videosource import CV2VideoSource, ReplaySource


def _read(cam, n):
    cam.open()
    try:
        return [cam.read_frame() for _ in range(n)]
    finally:
        cam.release()


def test_camera_clock_gives_hw_timestamps_and_frame_ids_at_the_frame_rate():
    frames = _read(SimulatedCamera(fps=500, seed=0), 50)
    assert all(f.ok for f in frames)
    ids = [f.camera_frame_id for f in frames]
    assert ids == list(range(50))
    hw = np.diff([f.hw_timestamp_ns for f in frames]) / 1e6
    assert np.allclose(hw, 2.0, atol=1e-3)                    # 500 fps, small drift only
    arrival = np.diff([f.t_arrival_ns for f in frames]) / 1e6
    assert abs(arrival.mean() - 2.0) < 0.3                     # paced in real time


def test_host_clock_has_no_hw_timestamp_or_counter():
    cam = SimulatedCamera(fps=500, clock='host')
    frames = _read(cam, 5)
    assert not cam.provides_hw_timestamps and not cam.provides_frame_ids
    assert all(f.hw_timestamp_ns is None and f.camera_frame_id is None for f in frames)


def test_drop_every_leaves_gaps_in_the_frame_counter():
    frames = _read(SimulatedCamera(fps=1000, drop_every=5), 20)
    gaps = np.diff([f.camera_frame_id for f in frames])
    assert set(gaps.tolist()) == {1, 2}
    assert (gaps == 2).sum() >= 3


def test_late_reader_skips_frames_like_a_camera_buffer():
    cam = SimulatedCamera(fps=1000)
    cam.open()
    a = cam.read_frame()
    time.sleep(0.05)                                           # ~50 frames go by
    b = cam.read_frame()
    cam.release()
    assert b.camera_frame_id - a.camera_frame_id > 20
    assert cam.skipped_frames > 20


def test_mouse_mode_draws_the_blob_at_the_target_or_nothing():
    cam = SimulatedCamera(fps=1000, motion='mouse')
    cam.open()
    assert cam.read_frame().image.min() == cam.background      # no target: nothing to track
    cam.set_target((100, 300))
    img = cam.read_frame().image
    ys, xs = np.nonzero(img < 128)
    assert abs(xs.mean() - 100) < 2 and abs(ys.mean() - 300) < 2
    cam.set_target(None)
    assert cam.read_frame().image.min() == cam.background
    cam.release()


def test_figure8_moves_and_turns_the_blob():
    cam = SimulatedCamera(fps=200, motion='figure8', period_s=1.0)
    frames = _read(cam, 60)
    centres = [np.nonzero(f.image < 128)[1].mean() for f in frames]
    assert max(centres) - min(centres) > 100


def test_source_specs():
    assert isinstance(sources.open_source('mouse'), SimulatedCamera)
    assert sources.open_source('mouse').motion == 'mouse'
    s = sources.open_source('synthetic:circle', fps=90)
    assert s.motion == 'circle' and s.fps == 90
    assert sources.open_source('synthetic').motion == 'figure8'
    assert sources.open_source('synthetic-host').clock == 'host'
    assert isinstance(sources.open_source('cv2:0'), CV2VideoSource)
    assert isinstance(sources.open_source('2'), CV2VideoSource)
    assert sources.is_replay('replay:x.mp4') and not sources.is_replay('file:x.mp4')
    with pytest.raises(ValueError):
        sources.open_source('nonsense')


def test_replay_and_file_specs(tmp_path):
    video = tmp_path / 'v.mp4'
    video.write_bytes(b'')
    assert isinstance(sources.open_source(f'replay:{video}'), ReplaySource)
    src = sources.open_source(f'file:{video}')
    assert isinstance(src, CV2VideoSource) and src.target == str(video)
    assert isinstance(sources.open_source(str(video)), CV2VideoSource)


def test_flir_specs_explain_a_missing_ptparadigms(monkeypatch, tmp_path):
    import sys
    monkeypatch.setenv('PTPARADIGMS_PATH', str(tmp_path))
    monkeypatch.delitem(sys.modules, 'custom_videosources', raising=False)
    with pytest.raises(ImportError, match='custom_videosources'):
        sources.open_source('aravis:0')


def test_null_stream_runs_the_engine_in_real_time():
    from phonotaxis.latest import LatestValue
    from phonotaxis.soundengine import NullOutputStream, PannedTone, StreamingSoundPlayer
    steering = LatestValue()
    steering.write({'azimuth': 1.0}, 7, time.perf_counter_ns())
    player = StreamingSoundPlayer(samplerate=8000, blocksize=80, steering=steering,
                                  steered_sound=PannedTone(freq=500, gain=0.5),
                                  stream_factory=NullOutputStream)
    try:
        for i in range(10):                                    # fresh values (older than max_age_s fade)
            steering.write({'azimuth': 1.0}, 7, time.perf_counter_ns())
            time.sleep(0.02)                                   # 10 ms blocks
        n = player.block_count
        assert 12 <= n <= 25
        log = player.get_log()
        assert (log['frame_id'][-5:] == 7).all()
        assert np.allclose((log['dac_ns'] - log['t_callback_ns'])[-5:] / 1e6, 5.0, atol=0.1)
        levels = player.stream.levels
        assert levels[1] > levels[0]                           # azimuth +1: right channel
    finally:
        player.close()


def test_create_player_null_backend():
    from phonotaxis import soundmodule
    from phonotaxis.soundengine import NullOutputStream, StreamingSoundPlayer
    player = soundmodule.create_player(backend='null')
    try:
        assert isinstance(player, StreamingSoundPlayer)
        assert isinstance(player.stream, NullOutputStream)
    finally:
        player.close()


def test_video_widget_maps_mouse_to_image_and_draws_overlays(qtbot):
    from phonotaxis.widgets.video_widget import VideoWidget
    w = VideoWidget()
    qtbot.addWidget(w)
    w.video_label.resize(640, 480)
    calls = []
    w.add_overlay(lambda painter, sx, sy: calls.append((sx, sy)))
    w.display_frame(np.full((240, 320), 200, np.uint8))        # shown at 2x
    assert calls and calls[-1] == (2.0, 2.0)
    assert w.label_to_image(320, 240) == (160.0, 120.0)
    assert w.label_to_image(-5, 10) is None
    cam = SimulatedCamera(motion='mouse')
    w.connect_mouse_source(cam)
    w.image_mouse_moved.emit((10.0, 20.0))
    assert cam._target == (10.0, 20.0)
