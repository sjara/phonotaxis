"""
Configuration file for phonotaxis application in a specific rig.
"""

CAMERA_INDEX = 0

# Video source of the pipeline examples and devel scripts (phonotaxis/sources.py):
# 'cv2:0' (the system's default camera, e.g. a webcam), 'aravis:0' / 'pyspin:0'
# (FLIR camera), 'mouse' or 'synthetic' (simulated camera, no camera needed),
# 'file:PATH', 'replay:PATH'.
VIDEO_SOURCE = 'cv2:0'

# Fixed delay from exposure to frame arrival, subtracted from the host arrival
# time for cameras without hardware timestamps (t_capture_source = HOST).
# Calibrate per camera with devel/devel_e2e_latency.py.
CAMERA_LATENCY_OFFSET_MS = 0.0

# Run Python's garbage collector only in the GUI thread (on a timer) instead of
# in whichever thread allocates (see phonotaxis/gcguard.py). Avoids collector
# pauses in the video/audio threads and off-thread destruction of Qt objects.
GC_IN_GUI_THREAD = True

# Run the state machine on its own thread (SessionController(threaded=True)) in
# paradigms that read this flag: video/task events then reach it without waiting
# for the GUI. Opt-in until the LED test confirms it on the rig.
THREADED_STATE_MACHINE = False

#HARDWARE_INTERFACE = 'arduino'  # Options: 'arduino', 'emulator'
HARDWARE_INTERFACE = 'emulator'  # Options: 'arduino', 'emulator'

ARDUINO_PORT = '/dev/ttyACM0' # COM4
ARDUINO_SAMPLING_INTERVAL = 10  # in milliseconds
ARDUINO_INPUTS_INVERTED = True  # Set to True if using pull-up resistors

# Type of the Arduino input pins: 'analog' (A0, A1, ...) or 'digital' (D2, D3, ...).
# Analog values range 0.0-1.0; digital values are True/False.
INPUT_PIN_TYPE = 'analog'

# Input pins (name -> pin number), in any order. Pin numbers refer to the
# analog or digital pins, according to INPUT_PIN_TYPE.
INPUT_PINS = {
    'L': 0,  # Pin A0 (if INPUT_PIN_TYPE = 'analog')
    'R': 1,  # Pin A1 (if INPUT_PIN_TYPE = 'analog')
}

# Output pins can be defined in any order
OUTPUT_PINS = {
    'ValveL': 13,  # Digital pin for water delivery 1
    'ValveR': 12,  # Digital pin for water delivery 2
}

# You can list available sound devices in Python with:
# python -c "import sounddevice as sd; print(sd.query_devices())"
SOUND_DEVICE = 15  # 32: Xonar 5.1 surround sound card

# Sound backend: 'portaudio' (cross-platform, uses sounddevice) or
#                'alsa' (Linux only, low-latency direct ALSA hw access)
# For ALSA, also set ALSA_DEVICE, ALSA_SAMPLERATE, and ALSA_PERIOD_SIZE.
SOUND_BACKEND = 'alsa'
ALSA_DEVICE = 'hw:D10s,0'  # Use card name (e.g. hw:D10s,0) or index (e.g. hw:1,0). Find with `aplay -l`
ALSA_SAMPLERATE = 384000  # Find possible sampling rates with `aplay -D hw:1,0 --dump-hw-params /dev/zero`
ALSA_PERIOD_SIZE = 1024  # frames per period (controls latency)

# For SOUND_BACKEND = 'stream' (StreamingSoundPlayer: one persistent stream,
# needed for sound steering). All sounds must use STREAM_SAMPLERATE.
STREAM_DEVICE = SOUND_DEVICE  # sounddevice id or name, e.g. 'hw:D10s,0'
STREAM_SAMPLERATE = 192000
STREAM_BLOCKSIZE = 128  # samples per block (latency vs CPU)
# Output buffer in seconds. 'low' lets PortAudio choose (8-11 ms measured on an
# onboard hw: device); an explicit value is much lower: 0.003 with 128-sample
# blocks gave 2.8 ms callback->DAC and no underflows at 48 kHz. Check the
# underflow count (player.underflow_count) on the rig before lowering it.
STREAM_LATENCY = 0.003

VIDEO_PATH = '/var/tmp/videophonotaxis/'
DATA_PATH = '/var/tmp/dataphonotaxis/'
