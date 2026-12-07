"""
Example 8 - Control values to sound: Observation -> ControlMapper ->
LatestValue -> StreamingSoundPlayer.

Modules: phonotaxis.detectors.ControlMapper (inline in the main chain) and
         phonotaxis.soundengine.StreamingSoundPlayer with a PannedTone.
Input:   the Observation of each frame (here its x position).
Output:  the tone's azimuth, updated in every audio block from the newest
         value (left of the image = left speaker).  The player's DAC log
         records, per audio block, which frame's value was used and how old
         it was.

The value never passes through the GUI or the state machine: the mapper
writes a LatestValue on the pipeline thread and the audio callback reads it.
When values stop coming (nothing tracked) the tone fades out after
max_age_s, and fades back in when they return.

What to look for:
  * the status shows the newest value, its frame, and the latency from the
    capture of that frame to the audio output (DAC), per block;
  * [s] switches the steered tone off and on (a state machine would do this
    with integer outputs: player.connect_state_machine(sm, steering_on=100,
    steering_off=101));
  * --sound null runs without a sound card (silent, same timing and log).

Try:
    python ex08_sound_steering.py --source mouse
    python ex08_sound_steering.py --source synthetic --sound null
"""

import numpy as np

import common
from phonotaxis.detectors import ControlMapper
from phonotaxis.soundengine import NullOutputStream, PannedTone, StreamingSoundPlayer, capture_to_dac_ms
from phonotaxis.timing import now_ns


def make_player(args, log):
    tone = PannedTone(freq=args.freq, gain=args.gain)
    if args.sound == 'stream':
        try:
            from phonotaxis import config
            device = getattr(config, 'STREAM_DEVICE', getattr(config, 'SOUND_DEVICE', None))
        except ImportError:
            device = None
        try:
            return StreamingSoundPlayer(device=device, steered_sound=tone), 'stream'
        except Exception as e:                      # no sound card, device busy, ...
            log(f'sound card unavailable ({e}); using the null stream')
    return StreamingSoundPlayer(steered_sound=tone, stream_factory=NullOutputStream), 'null'


class SteeringExample(common.ExampleWindow):
    def __init__(self, args):
        vt = common.make_video_thread(args)
        super().__init__('Example 8: steering a sound with the video', args, vt,
                         intro='Input: Observation (x).  Output: azimuth of a tone, applied '
                               'every audio block, with the frame it came from.')
        self.player, self.backend = make_player(args, self.log)
        width = vt.video_source.frame_width or 640
        # x = 0 .. width  ->  azimuth -1 (left) .. +1 (right), written to player.steering
        vt.add_module(ControlMapper('azimuth', 'x', in_range=(0, width), out_range=(-1, 1),
                                    output=self.player.steering))
        self.key('s', 'steered tone on/off',
                 lambda: self.player.set_steering_enabled(not self.player.steering_enabled))
        self.every(200, self.update_status)
        self.log(f'sound backend: {self.backend}  ({self.player.samplerate} Hz, '
                 f'{self.player.blocksize} samples per block)')
        self.start()

    def update_status(self):
        item = self.player.steering.read()
        log = self.player.get_log()[-200:]
        lat = capture_to_dac_ms(log)
        if item is None:
            value = 'none yet'
        else:
            age_ms = (now_ns() - item.t_capture_ns) / 1e6 if item.t_capture_ns else float('nan')
            value = f'{item.value}  frame {item.frame_id}  ({age_ms:.1f} ms since capture)'
        used = log['frame_id'][log['frame_id'] >= 0]
        self.set_status(
            f'newest value     {value}\n'
            f'steering         {"on" if self.player.steering_enabled else "off"}\n'
            f'audio blocks     {self.player.block_count}   underflows {self.player.underflow_count}\n\n'
            f'capture -> DAC latency, last {len(lat)} blocks with a value (ms)\n'
            f'  median {np.median(lat) if len(lat) else float("nan"):6.2f}   '
            f'p95 {np.percentile(lat, 95) if len(lat) else float("nan"):6.2f}\n'
            f'frames used by the last blocks: {used[-5:].tolist()}')

    def finish(self):
        log = self.player.get_log()
        lat = capture_to_dac_ms(log)
        self.player.close()
        common.report(backend=self.backend, blocks=int(len(log)),
                      blocks_with_value=int((log['frame_id'] >= 0).sum()),
                      latency_median_ms=float(np.median(lat)) if len(lat) else None,
                      latency_p95_ms=float(np.percentile(lat, 95)) if len(lat) else None,
                      underflows=int(self.player.underflow_count))


if __name__ == '__main__':
    p = common.parser(__doc__)
    p.add_argument('--sound', choices=('stream', 'null'), default='stream',
                   help="'stream': the sound card (falls back to null); 'null': silent, no sound card")
    p.add_argument('--freq', type=float, default=2000.0, help='tone frequency (Hz)')
    p.add_argument('--gain', type=float, default=0.1, help='tone amplitude (0-1)')
    args = p.parse_args()
    common.run(lambda: SteeringExample(args))
