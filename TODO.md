# To do items for phonotaxis project

* fix comment on"ARDUINO_INPUTS_INVERSE" in phonotaxis/config.py
* fix sources.py videosource so it correctly says "file not found" when given an invalid path (file does not exist)
    * also ahve it be able to take paths with ~/ or tell you that it cannot use them
* add the the computer mouse is an option in the documentation for module 1 in ./examples/pipeline/README.md
* check why the resultbus size is hardcoded to 2 in videomodule.py
* double check if dropped frames are handled automatically when the ffmpeg encoder can't keep up, or if we need to have phonotaxis do something specific if/when that happens

### EX1
* figure out why it is skipping frames on the aravis camera (226 fps, skips 6 frames over about a minute)
* figure out why it is failing to use hardware timestamps