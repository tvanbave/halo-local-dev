"""Read-only accounting for the bridge's finite transmit allowance."""
from collections import Counter, deque

from .migration import MAX_SEQUENCE


class RadioUsage:
    """Minute buckets are local to this process. The durable store owns the limit.

    Charge at allocation, even if the subsequent send is cancelled or fails.
    The estimate excludes the partial minute and uses at most 24 hours. Memory
    is bounded, and a multi-day pause never requires filling a gap with zeros.
    """

    def __init__(self, started_ms):
        self.started_ms = started_ms
        self.counts = Counter()
        self._buckets = deque()
        self._window = 0

    def _minute(self, now):
        minute = max(0, (now - self.started_ms) // 60_000)
        while self._buckets and self._buckets[0][0] < minute - 1440:
            self._window -= self._buckets.popleft()[1]
        return minute

    def record(self, now, purpose):
        minute = self._minute(now)
        if not self._buckets or self._buckets[-1][0] != minute:
            self._buckets.append([minute, 0])
        self._buckets[-1][1] += 1
        self._window += 1
        self.counts[purpose] += 1

    def status(self, now, remaining):
        minute = self._minute(now)
        sample = min(minute, 1440)
        used = self._window
        if self._buckets and self._buckets[-1][0] == minute:
            used -= self._buckets[-1][1]
        # Allow startup reads to settle. A silent bridge has no forecast.
        rate = round(used * 1440 / sample) if sample >= 60 else None
        days = remaining * sample // (used * 1440) if rate else None
        if remaining <= 0:
            warning = 'exhausted'
        elif remaining <= MAX_SEQUENCE // 100 or (days is not None and days <= 90):
            warning = 'critical'
        elif remaining <= MAX_SEQUENCE // 10 or (days is not None and days <= 365):
            warning = 'low'
        else:
            warning = None
        return dict(remaining=remaining, sample_minutes=sample, per_day=rate,
                    days_remaining=days, warning=warning, since_start=dict(self.counts))
