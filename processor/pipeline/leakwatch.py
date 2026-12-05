"""
Memory-leak detection for the long-running ingest processes, from a series of memory readings (MB).

    t = Trend("embedder", threshold_mb=1500, warmup=5, window=5)
    msg = t.add(footprint_mb)                 # None, or a one-line message when the series looks like a leak
    msg = t.add(footprint_mb, cause="2 new batch shapes")   # an explained step: raises the baseline instead
    t.report()                                # start / baseline / peak / last / growth / suspects / explained

A series is *suspect* when its last `window` readings are all more than `threshold_mb` above the baseline and the
newest is the highest of them (still rising). The baseline is the median of the first `warmup` readings, moved up
by explained steps. After a warning the trend re-arms at the current level, so one leak is reported once per
`threshold_mb` of growth, not on every reading. Pure Python; no psutil, no torch.
"""
from __future__ import annotations

from statistics import median
from typing import Any, Dict, List, Optional


class Trend:
    def __init__(self, name: str, threshold_mb: int, warmup: int = 5, window: int = 5):
        self.name = name
        self.threshold_mb = max(1, int(threshold_mb))
        self.warmup = max(1, warmup)
        self.window = max(1, window)
        self.readings: List[int] = []
        self.baseline: Optional[float] = None
        self.start: Optional[int] = None
        self.peak = 0
        self.suspects = 0
        self.explained_mb = 0
        self._armed_at: Optional[float] = None  # level a warning must exceed (baseline + threshold, then re-armed)

    def add(self, mb: Optional[int], cause: Optional[str] = None) -> Optional[str]:
        if mb is None or mb <= 0:
            return None
        mb = int(mb)
        if self.start is None:
            self.start = mb
        self.peak = max(self.peak, mb)
        previous = self.readings[-1] if self.readings else mb
        self.readings.append(mb)
        if self.baseline is None:
            if len(self.readings) >= self.warmup:
                self.baseline = median(self.readings[-self.warmup:])
                self._armed_at = self.baseline + self.threshold_mb
            return None
        if cause:
            step = max(0, mb - previous)
            self.baseline += step
            self._armed_at = max(self._armed_at or 0, self.baseline + self.threshold_mb)
            self.explained_mb += step
            return None
        recent = self.readings[-self.window:]
        if (len(recent) == self.window and min(recent) > self._armed_at and mb >= max(recent)):
            self.suspects += 1
            growth = mb - self.baseline
            self._armed_at = mb + self.threshold_mb  # report the next leak only after another threshold of growth
            return (f"{self.name}: memory {mb} MB, {growth:.0f} MB above its baseline of {self.baseline:.0f} MB "
                    f"over the last {self.window} readings with no explained cause (possible leak)")
        return None

    def report(self) -> Dict[str, Any]:
        last = self.readings[-1] if self.readings else None
        return {"start_mb": self.start, "baseline_mb": None if self.baseline is None else int(self.baseline),
                "peak_mb": self.peak or None, "last_mb": last,
                "growth_mb": None if (last is None or self.baseline is None) else int(last - self.baseline),
                "explained_mb": self.explained_mb, "suspects": self.suspects, "readings": len(self.readings)}
