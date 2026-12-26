"""Skyfall Brain — cross-platform Skydive-class desktop agent brain."""

import os
import sys

if sys.platform.startswith("linux"):
    # Keep AT-SPI IsEnabled active for full CUA accessibility trees without ever
    # flipping org.a11y.Status.ScreenReaderEnabled (which auto-launches GNOME Orca).
    os.environ.setdefault("CUA_DRIVER_RS_A11Y_ADVERTISE_MODE", "is_enabled_only")

__version__ = "0.2.30"
