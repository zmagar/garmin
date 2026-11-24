"""Shared test helpers (no fixtures, no health data).

``QuietLogs`` keeps the loader's deliberately noisy paths -- one log line per
broken file -- off the terminal, while leaving ``assertLogs`` working: it
installs its own handler.
"""

from __future__ import annotations

import logging
import unittest


def _restore_logging(handlers: list[logging.Handler], level: int) -> None:
    root = logging.getLogger()
    root.handlers[:] = handlers
    root.setLevel(level)


class QuietLogs(unittest.TestCase):
    """Base class that swaps the root handlers for a null one."""

    def setUp(self) -> None:
        root = logging.getLogger()
        handlers, level = list(root.handlers), root.level
        # Replace (not add to) the handlers: a StreamHandler left behind by a
        # previous test would still print.
        root.handlers[:] = [logging.NullHandler()]
        self.addCleanup(_restore_logging, handlers, level)
