"""Pure scheduling policy. All timestamps are UTC Unix seconds."""

from dataclasses import dataclass
from math import isfinite

HOUR = 3600
WEEK = 168 * HOUR
MAX_AGE = 30 * 60


@dataclass(frozen=True)
class Window:
    reset: int
    used: float

    def valid(self, observed: int, duration: int) -> bool:
        return (
            isfinite(self.used)
            and 0 <= self.used <= 100
            and observed < self.reset <= observed + duration + 60
        )


@dataclass(frozen=True)
class Quota:
    observed: int
    short: Window
    weekly: Window
    blocked: bool = False

    def fresh(self, now: int) -> bool:
        return (
            -30 <= now - self.observed < MAX_AGE
            and self.short.valid(self.observed, 5 * HOUR)
            and self.weekly.valid(self.observed, WEEK)
            and min(self.short.reset, self.weekly.reset) > now
        )

    @property
    def exhausted(self) -> bool:
        return self.blocked or max(self.short.used, self.weekly.used) >= 100


def priorities(quotas: dict[str, Quota | None], now: int, baseline: int) -> dict[str, int]:
    """Assign one tier per deadline group. Never infer a refill from elapsed time."""
    ready = {k: q for k, q in quotas.items() if q and q.fresh(now)}
    usable = {k: q for k, q in ready.items() if not q.exhausted}
    targets = {k: baseline for k in quotas}
    if not usable:
        return targets

    # Weekly capacity cannot be recovered by the next short reset. Within the
    # same weekly hour, spend the short window expiring first. Absolute UTC
    # buckets avoid priority churn as the clock advances between polls.
    deadlines = {k: (q.weekly.reset // HOUR, q.short.reset // 900) for k, q in usable.items()}
    tiers = {value: i for i, value in enumerate(sorted(set(deadlines.values()), reverse=True), 1)}
    for k, deadline in deadlines.items():
        targets[k] = baseline + tiers[deadline]
    for k, q in ready.items():
        if q.exhausted:
            targets[k] = baseline - 1
    return targets
