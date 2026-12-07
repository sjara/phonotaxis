"""
Open a VideoSource from a short spec string, for the devel scripts.

Moved to ``phonotaxis.sources`` (shared with the examples); see that module
for the specs (cv2:N, file:PATH, aravis:N, pyspin:N, mouse, synthetic, ...).
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from phonotaxis.sources import open_source, ptparadigms_path  # noqa: E402,F401
