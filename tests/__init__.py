"""Offline test package for the collector.

Importing this package puts ``tests/stubs`` first on ``sys.path`` so the fake
``requests`` and ``garmin_personal_api`` modules stand in for the real ones.
That is what makes ``python3 -m unittest`` work from the repository root with no
network access and without the third-party wheel installed.
"""

from __future__ import annotations

import sys
from pathlib import Path

STUBS_DIR = Path(__file__).resolve().parent / "stubs"

if str(STUBS_DIR) not in sys.path:
    sys.path.insert(0, str(STUBS_DIR))
