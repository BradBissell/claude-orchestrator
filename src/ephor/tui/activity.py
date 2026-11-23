"""Per-session CPU activity sampler for the sparkline column.

Samples the agent's CPU time on each TUI refresh tick (``/proc/<pid>/stat`` on
Linux, ``ps -o time=`` on macOS, via :mod:`ephor.osproc`). Each sample is the
fraction of one CPU core consumed since the previous tick — multi-core
processes saturate at 1.0. The TUI keeps a ring buffer per pid; SessionRow
maps it to ▁▂▃▄▅▆▇█ glyphs.

Read failures (pid gone, no /proc and no ps) silently drop the buffer —
sparkline just goes empty.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterable

from ephor import osproc

# Must match SessionRow's _SPARK_WIDTH so the buffer fills the column.
WINDOW = 16


def _read_cpu_seconds(pid: int) -> float | None:
    """User + system CPU seconds `pid` has used, or None if unreadable."""
    return osproc.cpu_seconds(pid)


class ActivitySampler:
    """Ring buffer of [0, 1] CPU samples keyed by agent_pid."""

    def __init__(self, window: int = WINDOW) -> None:
        self._window = window
        self._last: dict[int, tuple[float, float]] = {}  # pid → (wall_time, cpu_seconds)
        self._buf: dict[int, deque[float]] = {}

    def sample(self, pid: int) -> None:
        """Record one sample for pid. First call establishes baseline only."""
        now = time.monotonic()
        cpu = _read_cpu_seconds(pid)
        if cpu is None:
            self._last.pop(pid, None)
            return
        prev = self._last.get(pid)
        self._last[pid] = (now, cpu)
        if prev is None:
            return  # baseline; need a second tick to compute a delta
        prev_t, prev_cpu = prev
        dt = max(now - prev_t, 1e-3)
        frac = max(cpu - prev_cpu, 0.0) / dt
        if frac > 1.0:
            frac = 1.0
        self._buf.setdefault(pid, deque(maxlen=self._window)).append(frac)

    def samples_for(self, pid: int | None) -> list[float]:
        if pid is None:
            return []
        return list(self._buf.get(pid, ()))

    def prune(self, live_pids: Iterable[int]) -> None:
        """Drop buffers for pids no longer live, so dead sessions don't leak memory."""
        live = set(live_pids)
        for pid in list(self._last):
            if pid not in live:
                self._last.pop(pid, None)
                self._buf.pop(pid, None)
