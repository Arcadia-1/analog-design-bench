"""Thin shim delegating to shared/analog_signoff/layout_area_v3.py."""
from __future__ import annotations

import sys
from pathlib import Path

for _p in (Path("/opt/analog_signoff"), Path(__file__).resolve().parent, *(p / "shared" for p in Path(__file__).resolve().parents)):
    if (_p / "analog_signoff").is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from analog_signoff.layout_area_v3 import *  # noqa: F401,F403
