"""Standalone PyInstaller entrypoint for bundled Skyfall Brain executables."""

from __future__ import annotations

import multiprocessing
import sys

from skyfall_brain.__main__ import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
