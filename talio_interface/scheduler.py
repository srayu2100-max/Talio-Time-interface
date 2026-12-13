"""Runs each job on its schedule: every N minutes, or at set times, on chosen days."""
from __future__ import annotations

import logging
import queue
import threading
from datetime import datetime, timedelta
from typing import Optional

from .config import DAYS, JobConfig

log = logging.getLogger("talio.scheduler")


def next_run(job: JobConfig, after: datetime, last: Optional[datetime] = None) -> Optional[datetime]:
    """Next time `job` should run strictly after `after` (a timezone-aware local datetime)."""
    if not job.enabled or not job.days:
        return None
    allowed = {DAYS.index(d) for d in job.days}
    if job.every_minutes:
        step = timedelta(minutes=job.every_minutes)
        cand = (last + step) if last else after + timedelta(seconds=5)
        if cand <= after:
            cand = after + timedelta(seconds=1)
        for _ in range(8):
            if cand.weekday() in allowed:
                return cand
            cand = (cand + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return None
    for day in range(8):
        date = (after + timedelta(days=day)).date()
        if date.weekday() not in allowed:
            continue
        for t in sorted(job.at):
            h, m = map(int, t.split(":"))
            cand = datetime(date.year, date.month, date.day, h, m, tzinfo=after.tzinfo)
            if cand > after:
                return cand
    return None


class Scheduler(threading.Thread):
    def __init__(self, engine):
        super().__init__(name="talio-scheduler", daemon=True)
        self.engine = engine
        self.paused = False
        self.q: "queue.Queue[tuple[str, bool]]" = queue.Queue()
        self.stop_event = threading.Event()
        self.next: dict = {}
        self.last: dict = {}
        self.reset()

    def reset(self):
        now = datetime.now(self.engine.cfg.tz)
        self.next = {name: next_run(job, now) for name, job in self.engine.cfg.jobs.items()}

    def run_now(self, name: str):
        if name not in self.engine.cfg.jobs:
            raise KeyError(name)
        self.q.put((name, True))

    def stop(self):
        self.stop_event.set()

    def tick(self, now: datetime = None):
        now = now or datetime.now(self.engine.cfg.tz)
        if self.paused:
            return
        for name, job in self.engine.cfg.jobs.items():
            due = self.next.get(name)
            if due and due <= now:
                self.q.put((name, False))
                self.last[name] = now
                self.next[name] = next_run(job, now, now if job.every_minutes else None)

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.tick()
                try:
                    name, manual = self.q.get(timeout=1)
                except queue.Empty:
                    continue
                self.engine.run(name, manual=manual)
            except Exception:
                log.exception("Scheduler loop error")
                self.stop_event.wait(5)
