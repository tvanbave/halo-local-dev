"""Notice a connected relay that accepts writes but passes nothing back.

A relay light can keep its Bluetooth link and notifications up, accept every
write and deliver commands to the mesh, yet forward no mesh traffic back. The
bridge then sees no state at all. Automatic selection ranks by signal strength
only, so after any reconnect it may pick the same light again.

This module counts accepted writes since the last frame of any kind arrived from
the relay. Once at least SILENT_MIN_SENDS writes have gone unanswered for
SILENT_AFTER_MS, the relay is considered silent: it is skipped for a while
(longer each time it happens again) and the bridge reconnects to the next light.
A light that later passes traffic again has its record cleared. Only timing and
counts are kept; no frame content is stored.

dev99: a quiet mesh sends no writes, so that rule alone could take minutes. After
PROBE_QUIET_MS with nothing heard, the runtime sends one read-only probe through
the relay (to a light that recently answered). Each probe during which something
was sent and nothing at all came back is a miss; PROBE_MISSES misses in a row
make the relay silent. Any frame clears the misses. The first skip is short, so a
strong light that went quiet once is tried again soon.
"""
import time
from collections import deque

SILENT_AFTER_MS = 60_000
SILENT_MIN_SENDS = 3
PROBE_QUIET_MS = 20_000
PROBE_RETRY_MS = 5_000
PROBE_MISSES = 2
SKIP_FIRST_SECONDS = 5 * 60
SKIP_MAX_SECONDS = 24 * 3600
STORE_KEY = 'bluetooth_relay_health'
MAX_RECORDS = 32


def _skip_seconds(count):
    return min(SKIP_FIRST_SECONDS * 2 ** max(0, min(count, 16) - 1), SKIP_MAX_SECONDS)


class RelayHealth:
    def __init__(self, store, clock, wall=time.time):
        self.store, self.clock, self.wall = store, clock, wall
        self.address = None
        self._reset()
        self.last_switch = None
        self.started_ms = self.clock()
        self.connected_ms = None
        self.history = deque(maxlen=12)
        self.connections = 0
        self.failures = 0
        self.silences = 0

    def _reset(self):
        self.unanswered = 0
        self.first_unanswered_ms = None
        self.frames = 0
        self.total_sent = 0
        self.last_heard_ms = self.clock()
        self.probe_misses = 0
        self.probes = 0
        self._probe = None  # (started_ms, total_sent at start) while a probe runs
        self.last_probe_ms = None

    def _records(self):
        try:
            saved = self.store.get(STORE_KEY, {})
        except Exception:
            return {}
        return saved if isinstance(saved, dict) else {}

    def _save(self, records):
        if len(records) > MAX_RECORDS:
            keep = sorted(records, key=lambda a: records[a].get('at', 0), reverse=True)[:MAX_RECORDS]
            records = {a: records[a] for a in keep}
        self.store.set(STORE_KEY, records)

    def start(self, address):
        self.address = address
        self._reset()
        self.connected_ms = self.clock()
        self.connections += 1
        self._silent_exit = False

    def stop(self, *, failed=False):
        if failed:
            self.failures += 1
        if self.connected_ms is not None:
            self.history.appendleft({
                'address': self.address, 'ended_at': int(self.wall()),
                'duration_ms': max(0, self.clock() - self.connected_ms),
                'reason': 'silent' if self._silent_exit else 'error' if failed else 'disconnected',
                'frames': self.frames, 'writes': self.total_sent})
        self.connected_ms = None
        self.address = None
        self._reset()

    def sent(self):
        if self.address is None:
            return
        if not self.unanswered:
            self.first_unanswered_ms = self.clock()
        self.unanswered += 1
        self.total_sent += 1

    def heard(self):
        if self.address is None:
            return
        self.unanswered, self.first_unanswered_ms = 0, None
        self.last_heard_ms = self.clock()
        self.probe_misses = 0
        self.frames += 1
        if self.frames == 1:
            records = self._records()
            if self.address in records:
                # This light passes traffic again; forget its earlier silences.
                try:
                    records.pop(self.address)
                    self._save(records)
                except Exception:
                    pass  # health bookkeeping must never disturb receiving

    def probe_due(self):
        """True when the link has been quiet long enough for one read-only probe."""
        if self.address is None or self._probe is not None:
            return False
        now = self.clock()
        if now - self.last_heard_ms < PROBE_QUIET_MS:
            return False
        if self.last_probe_ms is None or self.last_probe_ms < self.last_heard_ms:
            return True
        return now - self.last_probe_ms >= (PROBE_RETRY_MS if self.probe_misses else PROBE_QUIET_MS)

    def probe_started(self):
        now = self.clock()
        self._probe = (now, self.total_sent)
        self.last_probe_ms = now
        self.probes += 1

    def probe_finished(self):
        """A probe that sent something and heard nothing at all since it began is a miss."""
        if self._probe is None:
            return
        started, mark = self._probe
        self._probe = None
        if self.address is not None and self.total_sent > mark and self.last_heard_ms < started:
            self.probe_misses += 1

    def silent(self):
        if self.address is None:
            return False
        if self.probe_misses >= PROBE_MISSES:
            return True
        return (self.unanswered >= SILENT_MIN_SENDS
                and self.first_unanswered_ms is not None
                and self.clock() - self.first_unanswered_ms >= SILENT_AFTER_MS)

    def mark_silent(self):
        self._silent_exit = True
        self.silences += 1
        address, now = self.address, int(self.wall())
        waited = self.clock() - self.first_unanswered_ms if self.first_unanswered_ms is not None else 0
        records = self._records()
        previous = records.get(address) if isinstance(records.get(address), dict) else {}
        count = int(previous.get('count', 0)) + 1
        records[address] = {'count': count, 'at': now, 'until': now + _skip_seconds(count)}
        try:
            self._save(records)
        except Exception:
            pass  # the switch still happens; the skip just is not remembered
        self.last_switch = {'from': address, 'at': now, 'unanswered_writes': self.unanswered,
                            'silent_seconds': waited // 1000, 'skipped_until': records[address]['until'],
                            'probe_misses': self.probe_misses}
        return self.last_switch

    def skipped(self):
        now = self.wall()
        return {address: record['until'] for address, record in self._records().items()
                if isinstance(record, dict) and isinstance(record.get('until'), (int, float)) and record['until'] > now}

    def status(self):
        now = self.clock()
        return {'watching': self.address, 'unanswered_writes': self.unanswered,
                'uptime_ms': max(0, now - self.started_ms),
                'connected_ms': max(0, now - self.connected_ms) if self.connected_ms is not None else None,
                'connections': self.connections, 'frames': self.frames, 'failures': self.failures, 'silent_switches': self.silences,
                'history': [dict(item) for item in self.history],
                'silent_for_ms': (self.clock() - self.first_unanswered_ms) if self.first_unanswered_ms is not None else 0,
                'quiet_for_ms': (self.clock() - self.last_heard_ms) if self.address is not None else 0,
                'probes': self.probes, 'probe_misses': self.probe_misses,
                'skipped': self.skipped(), 'last_switch': self.last_switch}
