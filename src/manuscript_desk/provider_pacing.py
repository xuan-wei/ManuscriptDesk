"""Share platform limits across both browser engines and all tenants."""

import time
from collections import Counter
from contextlib import contextmanager
from threading import Condition

from .browser_pool import BROWSERS, CONTEXTS, PoolStopped


class ProviderPacing:
    def __init__(self, stop, total):
        self.stop = stop
        self.total = total
        self.condition = Condition()
        self.active = Counter()
        self.by_engine = Counter()
        self.by_owner = Counter()
        self.by_lane = Counter()
        self.started = {}
        self.finished = {}
        self.reserved = {}

    def _delay(self, name, rule):
        # With one slot the gap starts on completion. With multiple slots
        # stagger starts instead so a positive interval still allows overlap.
        previous = self.finished if rule["parallel"] == 1 else self.started
        return previous.get(name, float("-inf")) + rule["gap"] - time.monotonic()

    def _has_space(self, owner, name, rule, engine):
        return (
            self.active[name] < rule["parallel"]
            and sum(self.active.values()) < min(self.total, rule["system_total"])
            and (engine != "playwright" or self.by_engine[engine] < BROWSERS * CONTEXTS)
            and self.by_owner[owner] < rule["owner_total"]
            and self.by_lane[owner, name] < rule["owner_parallel"]
        )

    def available(self, owner, name, rule, pending, owner_pending, lane_pending, engine, engine_pending, total_pending):
        with self.condition:
            return (
                total_pending < rule["system_total"]
                and (engine != "playwright" or engine_pending < BROWSERS * CONTEXTS)
                and pending < rule["parallel"]
                and owner_pending < rule["owner_total"]
                and lane_pending < rule["owner_parallel"]
                and self._has_space(owner, name, rule, engine)
                and self._delay(name, rule) <= 0
                and time.monotonic() >= self.reserved.get(name, float("-inf")) + rule["gap"]
            )

    def dispatched(self, name):
        with self.condition:
            self.reserved[name] = time.monotonic()

    @contextmanager
    def slot(self, owner, name, rule, engine):
        with self.condition:
            while True:
                if self.stop.is_set():
                    raise PoolStopped()
                if self._has_space(owner, name, rule, engine) and self._delay(name, rule) <= 0:
                    break
                self.condition.wait(timeout=0.1)
            self.active[name] += 1
            self.by_engine[engine] += 1
            self.by_owner[owner] += 1
            self.by_lane[owner, name] += 1
            self.started[name] = time.monotonic()
        try:
            yield
        finally:
            with self.condition:
                self.active[name] -= 1
                self.by_engine[engine] -= 1
                self.by_owner[owner] -= 1
                self.by_lane[owner, name] -= 1
                if not self.by_owner[owner]:
                    del self.by_owner[owner]
                if not self.by_lane[owner, name]:
                    del self.by_lane[owner, name]
                self.finished[name] = time.monotonic()
                self.condition.notify_all()
