# Examples and demos of the core modules

## Pipeline examples (one module at a time)

`pipeline/` has one example per module of the video pipeline (capture and timestamps, main
chain, kinematics, zone and threshold detectors, task logic, events to the state machine,
sound steering, recording, replay). Each states its input and output, runs on a simulated
camera without a rig (`--source mouse` or `synthetic`) or on any real camera (`--source
cv2:0`, `aravis:0`), and is checked by `tests/test_examples.py`. See
[`pipeline/README.md`](pipeline/README.md).

## Core modules

1. `example_gui_minimal.py`: Tests Qt installation. You should see a window with minimal text on it.
2. `example_video_tracking.py`: Demo video and object tracking. You should see a window with b/w video from your camera and red dot tracking a black object.
3. `example_arduino_analog_inputs.py`: Plot the Arduino analog inputs.
4. `example_arduino_control_widget.py`: Monitor whether Arduino analog inputs cross threshold and control Arduino digital outputs.
5. `example_statematrix.py`: Example of how to create a state matrix.
6. `example_alsa_sound.py`: Play a sound with a selectable backend (`alsa` or `portaudio`).

## Examples of loading data
1. `example_load_data.py`: Example of loading HDF5 data file created by phonotaxis.
2. `example_load_video_tracking.py`: Load and plot centroid data from HDF5 file.
3. `example_read_video_frame.py`: Read and display the first video frame using OpenCV.

## Small tasks
* `example_initzone_and_ports.py`: Example task showing how to use the video initiation zone, and water delivery. It saves the data (including video tracking) to an HDF5 file.
* `example_water_on_poke.py`: Water reward and sound playback triggered by a poke on either port.
* `example_sound_on_roi.py`: A sound is presented when an object enters the initiation zone; the user indicates with arrow keys whether it came from the left or right.
