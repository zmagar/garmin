"""The weekly summary: one message on Sunday evening about the week that ended.

Same shape as ``collector/briefing`` and deliberately the same machinery -- the
template is the source of truth, the local model may only reword it, ``guard``
decides whether it did, and one Home Assistant push delivers it. What is different
is the period (an ISO week, not a morning), the items (running, load, sleep, HRV,
the fitness estimate), and the verdict word: ``Week``.
"""

from . import facts, message, run

__all__ = ["facts", "message", "run"]
