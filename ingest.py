"""One bounded writer for the SQLite store.

Collectors never touch SQLite. They put small jobs on a bounded queue and move
on, so a slow disk, a stalled writer or a busy provider can delay data but can
never stall another collector. A full queue drops the newest job and counts the
drop per source.

Repeated samples are expendable. Markers, errors and source state are not, so
they go to a separate small queue that the writer always drains first.

The writer applies jobs in one transaction per batch, records per-source state
and keeps the coverage ledger. A capture counts as saved only after the final
receipt has been written; `close()` says whether that happened.
"""
from __future__ import annotations

import queue
import threading
import time

SENTINEL = object()
BATCH_LIMIT = 250
BATCH_SECONDS = 0.02


class Writer:
    """Single writer thread over one Store connection."""

    def __init__(self, store, maxsize=4000, urgent_size=512):
        self.store = store
        self.queue = queue.Queue(maxsize=maxsize)
        self.urgent = queue.Queue(maxsize=urgent_size)
        self.lock = threading.Lock()
        self.drops = {}
        self.failed = None
        self.finalized = False
        self.gate = threading.Event()
        self.gate.set()
        self.stop_flag = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    # --- producer side ------------------------------------------------------

    def put(self, job, source=None, urgent=False):
        """Queue one job. False means the queue was full and the job was dropped."""
        try:
            (self.urgent if urgent else self.queue).put_nowait(job)
            return True
        except queue.Full:
            if source:
                with self.lock:
                    self.drops[source] = self.drops.get(source, 0) + 1
            return False

    def samples(self, sid, t, rows, gap):
        return self.put(('samples', sid, t, rows, gap), 'NVIDIA')

    def event(self, sid, t, source, kind, text, latency=None, event_key=None, gap=60.0):
        keep = source == 'Session' or kind in ('unavailable', 'stop_partial', 'online', 'model_load')
        return self.put(('event', sid, t, source, kind, text, latency, event_key, gap),
                        source, urgent=keep)

    def state(self, sid, source, state, detail=None):
        return self.put(('state', sid, source, state, detail), urgent=True)

    def finish(self, sid, duration, drops=None, lagging=(), timeout=6.0):
        """Queue the receipt behind all pending data. False means it could not be queued."""
        try:
            self.queue.put(('finish', sid, duration, dict(drops or {}), tuple(lagging)), timeout=timeout)
            return True
        except queue.Full:
            return False

    def stall(self):
        """Hold the writer. Test hook: proves producers never wait on the disk."""
        self.gate.clear()

    def resume(self):
        self.gate.set()

    # --- writer side --------------------------------------------------------

    def _run(self):
        while True:
            self.gate.wait()
            batch, last = self._take()
            if batch:
                try:
                    self._apply(batch)
                except Exception as exc:  # a store error must never be silent
                    self.failed = exc
                    self.stop_flag.set()
                    break
            if last:
                break
            if not batch and self.stop_flag.is_set():
                break
        self.finalized = self.finalized and self.failed is None

    def _take(self):
        """One batch, urgent lane first. Returns (jobs, saw_sentinel)."""
        batch, last = [], False
        while len(batch) < BATCH_LIMIT:
            try:
                batch.append(self.urgent.get_nowait())
            except queue.Empty:
                break
        if not batch:
            try:
                job = self.queue.get(timeout=0.1)
            except queue.Empty:
                return [], False
            if job is SENTINEL:
                return [], True
            batch.append(job)
        deadline = time.monotonic() + BATCH_SECONDS
        while len(batch) < BATCH_LIMIT and time.monotonic() <= deadline:
            try:
                nxt = self.urgent.get_nowait()
            except queue.Empty:
                try:
                    nxt = self.queue.get_nowait()
                except queue.Empty:
                    break
            if nxt is SENTINEL:
                last = True
                break
            batch.append(nxt)
        return batch, last

    def _apply(self, batch):
        with self.store.db:
            for job in batch:
                kind = job[0]
                if kind == 'samples':
                    _, sid, t, rows, gap = job
                    self.store._insert_readings(sid, t, rows, gap)
                elif kind == 'event':
                    _, sid, t, source, name, text, latency, key, gap = job
                    self.store._insert_event(sid, t, source, name, text, latency, key, gap)
                elif kind == 'state':
                    _, sid, source, state, detail = job
                    self.store._note_source(sid, source, state, detail)
                else:
                    self._finish(job)

    def _finish(self, job):
        _, sid, duration, drops, lagging = job
        when = self.store.latest(sid)
        self.store._insert_event(sid, when, 'Session', 'stop', 'Recording stopped', None, None, 60.0)
        for name in lagging:
            self.store._insert_event(sid, when, 'Session', 'stop_partial',
                                     name + ' collector did not stop in time; saved data is kept',
                                     None, None, 60.0)
        self.store._finish(sid, duration)
        self.store._close_sources(sid, drops)
        self.finalized = True

    def close(self, timeout=6.0):
        """Drain, apply the receipt and close the store. True means durable."""
        try:
            self.queue.put(SENTINEL, timeout=timeout)
        except queue.Full:
            self.stop_flag.set()
        self.thread.join(timeout)
        if self.thread.is_alive():
            return False
        try:
            self.store.close()
        except Exception:
            return False
        return self.finalized and self.failed is None
