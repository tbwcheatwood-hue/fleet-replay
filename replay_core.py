"""Fleet Replay's local, read-only collectors and SQLite session store."""
from __future__ import annotations

import csv
from collections import OrderedDict
from dataclasses import dataclass
import http.client
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
from urllib.parse import urlsplit

from ingest import Writer

VERSION = '0.2.0'
GPU_FIELDS = 'uuid,pci.bus_id,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw'
MAX_BODY = 1_000_000
MAX_LINE = 512_000
MAX_SECONDS = 8 * 60 * 60
SCHEMA_VERSION = 4
ROLLUP_SECONDS = 10.0
MAX_WINDOW_ROWS = 40_000
MAX_WINDOW_EVENTS = 4_000
COLLECTORS = {
    'LM Studio': (1234, '/api/v1/models', 'FLEET_REPLAY_LM_STUDIO_TOKEN'),
    'Ollama': (11434, '/api/ps', None),
    'Temu Borg': (5173, '/api/swarm/tail', 'FLEET_REPLAY_TEMU_TOKEN'),
}
NVIDIA_TIMEOUT = 2.5
WORKER_STOP_SECONDS = 6.0
EVENT_KINDS = {
    'inference_dispatch': 'Request dispatched',
    'inference_complete': 'Request completed',
    'inference_error': 'Request failed',
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
 id INTEGER PRIMARY KEY, name TEXT NOT NULL, start REAL NOT NULL,
 end REAL, duration REAL, interval REAL NOT NULL, demo INTEGER NOT NULL,
 sources TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS samples(
 session INTEGER NOT NULL REFERENCES sessions(id), t REAL NOT NULL,
 gpu TEXT NOT NULL, bus TEXT NOT NULL, name TEXT NOT NULL,
 util REAL, used REAL, total REAL, temp REAL, watts REAL,
 PRIMARY KEY(session,t,gpu)
);
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY, session INTEGER NOT NULL REFERENCES sessions(id), t REAL NOT NULL,
 source TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL,
 latency REAL, event_key TEXT,
 UNIQUE(session,source,event_key)
);
CREATE INDEX IF NOT EXISTS events_time ON events(session,t,id);
"""


class SchemaTooNew(RuntimeError):
    """The capture was written by a newer Fleet Replay."""


def schema_version(db):
    try:
        row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    except sqlite3.OperationalError:
        return 0
    try:
        return int(row[0]) if row else 0
    except (TypeError, ValueError):
        return 0


def _to_1(db):
    """Version 1: a ledger row beside the v0.1 tables. No capture data is changed."""
    db.execute('CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version','1')")


def _to_2(db):
    """Version 2: stable per-session device identity, backfilled from what v0.1 recorded."""
    db.execute('CREATE TABLE IF NOT EXISTS devices(session INTEGER NOT NULL, gpu TEXT NOT NULL, '
               'bus TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(session,gpu))')
    db.execute('INSERT OR IGNORE INTO devices(session,gpu,bus,name) '
               'SELECT session,gpu,bus,name FROM samples GROUP BY session,gpu')
    db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version','2')")


ROLLUP_COLUMNS = ('rollups(session,gpu,bucket,t0,t1,n,util_lo,util_hi,used_lo,used_hi,total,'
                  'temp_lo,temp_hi,watts_lo,watts_hi)')
ROLLUP_SELECT = ('SELECT ?,gpu,CAST(t/? AS INTEGER) AS bucket,min(t),max(t),count(*),min(util),max(util),min(used),'
                 'max(used),max(total),min(temp),max(temp),min(watts),max(watts) FROM samples '
                 'WHERE session=? AND t>=? AND t<? GROUP BY gpu,bucket')
ROLLUP_UPDATE = ('ON CONFLICT(session,gpu,bucket) DO UPDATE SET t0=excluded.t0,t1=excluded.t1,n=excluded.n,'
                 'util_lo=excluded.util_lo,util_hi=excluded.util_hi,used_lo=excluded.used_lo,'
                 'used_hi=excluded.used_hi,total=excluded.total,temp_lo=excluded.temp_lo,'
                 'temp_hi=excluded.temp_hi,watts_lo=excluded.watts_lo,watts_hi=excluded.watts_hi')


def _refresh_rollups(db, sid, lo, hi):
    """Recompute every rollup bucket that sample times in [lo,hi) touch."""
    db.execute('INSERT INTO ' + ROLLUP_COLUMNS + ' ' + ROLLUP_SELECT + ' ' + ROLLUP_UPDATE,
               (sid, ROLLUP_SECONDS, sid, lo, hi))


def rebuild_rollups(db, sid):
    """Full, deterministic rebuild for one session. Used by migration and repair."""
    db.execute('DELETE FROM rollups WHERE session=?', (sid,))
    db.execute('DELETE FROM rollup_cover WHERE session=?', (sid,))
    row = db.execute('SELECT min(t),max(t) FROM samples WHERE session=?', (sid,)).fetchone()
    if row is None or row[0] is None:
        return 0
    _refresh_rollups(db, sid, row[0] - 1, row[1] + 1)
    db.execute('INSERT OR REPLACE INTO rollup_cover(session,lo,hi) VALUES(?,?,?)',
               (sid, math.floor(row[0] / ROLLUP_SECONDS) * ROLLUP_SECONDS,
                math.ceil(row[1] / ROLLUP_SECONDS) * ROLLUP_SECONDS))
    return db.execute('SELECT count(*) FROM rollups WHERE session=?', (sid,)).fetchone()[0]


def _to_3(db):
    """Version 3: fixed-width min/max buckets so a wide view never reads every sample."""
    db.execute('CREATE TABLE IF NOT EXISTS rollups(session INTEGER NOT NULL, gpu TEXT NOT NULL, '
               'bucket INTEGER NOT NULL, t0 REAL NOT NULL, t1 REAL NOT NULL, n INTEGER NOT NULL, '
               'util_lo REAL, util_hi REAL, used_lo REAL, used_hi REAL, total REAL, '
               'temp_lo REAL, temp_hi REAL, watts_lo REAL, watts_hi REAL, '
               'PRIMARY KEY(session,gpu,bucket))')
    db.execute('CREATE TABLE IF NOT EXISTS rollup_cover(session INTEGER PRIMARY KEY, '
               'lo REAL NOT NULL, hi REAL NOT NULL)')
    for (sid,) in db.execute('SELECT id FROM sessions').fetchall():
        rebuild_rollups(db, sid)
    db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version','3')")


def _to_4(db):
    """Version 4: per-source health and a coverage ledger beside the capture."""
    db.execute('CREATE TABLE IF NOT EXISTS sources(session INTEGER NOT NULL, source TEXT NOT NULL, '
               'state TEXT NOT NULL, detail TEXT, last_success REAL, last_attempt REAL, '
               'drops INTEGER NOT NULL DEFAULT 0, samples INTEGER NOT NULL DEFAULT 0, '
               'events INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL, '
               'PRIMARY KEY(session,source))')
    db.execute('CREATE TABLE IF NOT EXISTS coverage(session INTEGER NOT NULL, source TEXT NOT NULL, '
               'lo REAL NOT NULL, hi REAL NOT NULL, samples INTEGER NOT NULL DEFAULT 0, '
               'events INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(session,source,lo))')
    # Seed from what is already saved. This claims only that data exists in that
    # window; it does not claim the collector was healthy at the time.
    for (sid,) in db.execute('SELECT id FROM sessions').fetchall():
        row = db.execute('SELECT min(t),max(t),count(*) FROM samples WHERE session=?', (sid,)).fetchone()
        if row and row[0] is not None:
            db.execute('INSERT OR IGNORE INTO sources(session,source,state,detail,last_success,last_attempt,'
                       'drops,samples,events,updated) VALUES(?,?,?,?,?,?,0,?,0,?)',
                       (sid, 'NVIDIA', 'stopped', 'backfilled from existing samples', row[1], row[1],
                        row[2], time.time()))
            db.execute('INSERT OR IGNORE INTO coverage(session,source,lo,hi,samples,events) VALUES(?,?,?,?,?,0)',
                       (sid, 'NVIDIA', row[0], row[1], row[2]))
        for (src,) in db.execute('SELECT DISTINCT source FROM events WHERE session=?', (sid,)).fetchall():
            r = db.execute('SELECT min(t),max(t),count(*) FROM events WHERE session=? AND source=?',
                           (sid, src)).fetchone()
            db.execute('INSERT OR IGNORE INTO sources(session,source,state,detail,last_success,last_attempt,'
                       'drops,samples,events,updated) VALUES(?,?,?,?,?,?,0,0,?,?)',
                       (sid, src, 'stopped', 'backfilled from existing events', r[1], r[1], r[2], time.time()))
            db.execute('INSERT OR IGNORE INTO coverage(session,source,lo,hi,samples,events) VALUES(?,?,?,?,0,?)',
                       (sid, src, r[0], r[1], r[2]))
    db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version','4')")


MIGRATIONS = {1: _to_1, 2: _to_2, 3: _to_3, 4: _to_4}


def default_db():
    base = os.environ.get('XDG_DATA_HOME') or str(Path.home() / '.local/share')
    return Path(base) / 'fleet-replay' / 'sessions.sqlite3'


def clean(s, limit=120):
    return ''.join(c if c.isprintable() else ' ' for c in str(s))[:limit].strip()


def number(s, minimum=0, maximum=1e8):
    if isinstance(s, bool):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) and minimum <= v <= maximum else None
    except (TypeError, ValueError, OverflowError):
        return None


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        # The ingest writer is the single owner of this connection and serialises every
        # statement, so the connection is opened for its thread even though the Recorder
        # creates it on the caller's thread.
        self.db = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript(SCHEMA)
        self.backup_path = None
        self.schema_version = self.migrate()

    def migrate(self):
        version = schema_version(self.db)
        if version > SCHEMA_VERSION:
            self.db.close()
            raise SchemaTooNew('This capture was written by a newer Fleet Replay (schema %d). '
                               'Update the app before you open it.' % version)
        if version < SCHEMA_VERSION:
            if self.has_captures():
                self.backup(version)
            for target in range(version + 1, SCHEMA_VERSION + 1):
                with self.db:
                    MIGRATIONS[target](self.db)
            try:
                self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            except sqlite3.Error:
                pass
        return SCHEMA_VERSION

    def has_captures(self):
        """A v0.1 database has rows but no version ledger; an empty new file has neither."""
        try:
            return bool(self.db.execute('SELECT 1 FROM sessions LIMIT 1').fetchone())
        except sqlite3.OperationalError:
            return False

    def backup(self, version):
        stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
        target = self.path.with_name('%s.bak-v%d-%s' % (self.path.name, version, stamp))
        dst = sqlite3.connect(target)
        try:
            # SQLite backup API: a consistent snapshot even while WAL writes are open.
            self.db.backup(dst)
        finally:
            dst.close()
        os.chmod(target, 0o600)
        self.backup_path = target
        return target

    def close(self):
        self.db.close()

    def start(self, name, wall, interval, demo=False, sources=()):
        with self.db:
            cur = self.db.execute(
                'INSERT INTO sessions(name,start,interval,demo,sources) VALUES(?,?,?,?,?)',
                (clean(name, 80) or 'Untitled capture', wall, interval, int(demo), ', '.join(sources)))
            return cur.lastrowid

    def finish(self, sid, duration):
        with self.db:
            self._finish(sid, duration)

    def sessions(self):
        return self.db.execute('SELECT * FROM sessions ORDER BY id DESC LIMIT 500').fetchall()

    def session(self, sid):
        return self.db.execute('SELECT * FROM sessions WHERE id=?', (sid,)).fetchone()

    def readings(self, sid, left=None, right=None):
        if left is None:
            return self.db.execute('SELECT * FROM samples WHERE session=? ORDER BY t,gpu', (sid,)).fetchall()
        return self.db.execute('SELECT * FROM samples WHERE session=? AND t BETWEEN ? AND ? ORDER BY t,gpu',
                               (sid,left,right)).fetchall()

    def events(self, sid, left=None, right=None):
        if left is None:
            return self.db.execute('SELECT * FROM events WHERE session=? ORDER BY t,id', (sid,)).fetchall()
        return self.db.execute('SELECT * FROM events WHERE session=? AND t BETWEEN ? AND ? ORDER BY t,id',
                               (sid,left,right)).fetchall()

    def latest(self, sid):
        return self.db.execute(
            'SELECT max(t) FROM (SELECT max(t) AS t FROM samples WHERE session=? UNION ALL '
            'SELECT max(t) AS t FROM events WHERE session=?)', (sid, sid)).fetchone()[0] or 0

    def _insert_readings(self, sid, t, records, gap=5.0):
        """No commit here: the writer owns the transaction."""
        bucket = int(t // ROLLUP_SECONDS) * ROLLUP_SECONDS
        self.db.executemany('INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?)',
                            [(sid, t, *r) for r in records])
        self.db.executemany('INSERT OR IGNORE INTO devices(session,gpu,bus,name) VALUES (?,?,?,?)',
                            [(sid, r[0], r[1], r[2]) for r in records])
        # Keep this bucket exact. Only the rows in one bucket are read, so the cost
        # stays small even at a fast sampling interval.
        _refresh_rollups(self.db, sid, bucket, bucket + ROLLUP_SECONDS)
        self.db.execute('INSERT INTO rollup_cover(session,lo,hi) VALUES(?,?,?) '
                        'ON CONFLICT(session) DO UPDATE SET lo=min(lo,excluded.lo), hi=max(hi,excluded.hi)',
                        (sid, bucket, bucket + ROLLUP_SECONDS))
        self.db.execute('UPDATE sources SET last_success=?, last_attempt=? WHERE session=? AND source=?',
                        (t, t, sid, 'NVIDIA'))
        self._note_coverage(sid, 'NVIDIA', t, gap, samples=len(records))

    def write_readings(self, sid, t, records, gap=5.0):
        with self.db:
            self._insert_readings(sid, t, records, gap)

    def _insert_event(self, sid, t, source, kind, text, latency=None, event_key=None, gap=60.0):
        cur = self.db.execute('INSERT OR IGNORE INTO events(session,t,source,kind,text,latency,event_key) '
                              'VALUES (?,?,?,?,?,?,?)',
                              (sid, max(t, 0), source, kind, clean(text, 240), latency, event_key))
        if cur.rowcount:
            self._note_coverage(sid, source, max(t, 0), gap, events=1)

    def _note_coverage(self, sid, source, t, gap, samples=0, events=0):
        """Extend the last coverage row when it is close, otherwise open a new one."""
        row = self.db.execute('SELECT rowid AS rid, hi FROM coverage WHERE session=? AND source=? '
                              'ORDER BY hi DESC LIMIT 1', (sid, source)).fetchone()
        if row is not None and t - row['hi'] <= gap and row['hi'] - t <= gap:
            self.db.execute('UPDATE coverage SET lo=min(lo,?), hi=max(hi,?), samples=samples+?, '
                            'events=events+? WHERE rowid=?', (t, t, samples, events, row['rid']))
        else:
            self.db.execute('INSERT INTO coverage(session,source,lo,hi,samples,events) VALUES(?,?,?,?,?,?)',
                            (sid, source, t, t, samples, events))

    def _note_source(self, sid, source, state, detail=None):
        now = time.time()
        self.db.execute('INSERT INTO sources(session,source,state,detail,last_success,last_attempt,'
                        'drops,samples,events,updated) VALUES(?,?,?,?,NULL,?,0,0,0,?) '
                        'ON CONFLICT(session,source) DO UPDATE SET state=excluded.state, '
                        'detail=excluded.detail, last_attempt=excluded.last_attempt, updated=excluded.updated',
                        (sid, source, state, clean(detail, 180) if detail else None, now, now))

    def note_source(self, sid, source, state, detail=None):
        with self.db:
            self._note_source(sid, source, state, detail)

    def source_states(self, sid):
        return self.db.execute('SELECT * FROM sources WHERE session=? ORDER BY source', (sid,)).fetchall()

    def coverage(self, sid):
        return self.db.execute('SELECT * FROM coverage WHERE session=? ORDER BY source,lo', (sid,)).fetchall()

    def _finish(self, sid, duration):
        self.db.execute('UPDATE sessions SET end=?,duration=? WHERE id=?',
                        (time.time(), max(duration, 0), sid))

    def _close_sources(self, sid, drops):
        now = time.time()
        drops = drops or {}
        samples = self.db.execute('SELECT count(*) FROM samples WHERE session=?', (sid,)).fetchone()[0]
        self.db.execute("INSERT INTO sources(session,source,state,detail,last_success,last_attempt,drops,"
                        "samples,events,updated) VALUES(?,?,'stopped',NULL,NULL,?,?,?,0,?) "
                        "ON CONFLICT(session,source) DO UPDATE SET "
                        "state=CASE WHEN sources.state='error' THEN 'error' ELSE 'stopped' END, "
                        "drops=excluded.drops, samples=excluded.samples, updated=excluded.updated",
                        (sid, 'NVIDIA', now, drops.get('NVIDIA', 0), samples, now))
        for (src,) in self.db.execute('SELECT DISTINCT source FROM events WHERE session=?', (sid,)).fetchall():
            count = self.db.execute('SELECT count(*) FROM events WHERE session=? AND source=?',
                                    (sid, src)).fetchone()[0]
            self.db.execute("INSERT INTO sources(session,source,state,detail,last_success,last_attempt,"
                            "drops,samples,events,updated) VALUES(?,?,'stopped',NULL,NULL,?,?,0,?,?) "
                            "ON CONFLICT(session,source) DO UPDATE SET "
                            "state=CASE WHEN sources.state='error' THEN 'error' ELSE 'stopped' END, "
                            "drops=excluded.drops, events=excluded.events, updated=excluded.updated",
                            (sid, src, now, drops.get(src, 0), count, now))

    def rebuild_rollups(self, sid=None):
        with self.db:
            if sid is not None:
                return rebuild_rollups(self.db, sid)
            return sum(rebuild_rollups(self.db, row[0]) for row in
                       self.db.execute('SELECT id FROM sessions').fetchall())

    def devices(self, sid):
        return self.db.execute('SELECT gpu,bus,name FROM devices WHERE session=? ORDER BY bus,gpu',
                               (sid,)).fetchall()

    def last_sample(self, sid):
        """Newest sample time. Uses the (session,t) index, not a full scan."""
        return self.db.execute('SELECT max(t) FROM samples WHERE session=?', (sid,)).fetchone()[0] or 0.0

    def window(self, sid, left, right, limit=MAX_WINDOW_ROWS):
        """Bounded, indexed samples for one viewport. Never returns the whole session by surprise."""
        rows = self.db.execute('SELECT gpu,t,util,used,total,temp,watts,bus,name FROM samples '
                               'WHERE session=? AND t BETWEEN ? AND ? ORDER BY t,gpu LIMIT ?',
                               (sid, left, right, limit + 1)).fetchall()
        truncated = len(rows) > limit
        return list(rows[:limit]), truncated

    def events_window(self, sid, left, right, limit=MAX_WINDOW_EVENTS):
        rows = self.db.execute('SELECT * FROM events WHERE session=? AND t BETWEEN ? AND ? '
                               'ORDER BY t,id LIMIT ?', (sid, left, right, limit + 1)).fetchall()
        return list(rows[:limit]), len(rows) > limit

    def _cover(self, sid):
        return self.db.execute('SELECT lo,hi FROM rollup_cover WHERE session=?', (sid,)).fetchone()

    def rollups_cover(self, sid, left, right):
        row = self._cover(sid)
        return bool(row) and row['lo'] <= left + 1e-9 and row['hi'] >= right - 1e-9

    def envelope(self, sid, left, right, bucket, source='auto'):
        """One row per bucket per GPU: count, first/last time and min/max. Gaps stay gaps.

        With source='auto' a wide range is answered from the 10 s rollup table when
        that table covers the range, so the session rows are never read. Anything
        narrower or partly uncovered falls back to the raw samples.
        """
        bucket = max(bucket, 0.001)
        if source == 'auto':
            cover = self._cover(sid)
            usable = bool(cover) and bucket >= ROLLUP_SECONDS
            source = 'rollups' if usable else 'samples'
            if usable:
                # The rollup table spans exactly the buckets that hold samples. Clamp to it
                # instead of inventing points outside the recorded window.
                left, right = max(left, cover['lo']), min(right, cover['hi'])
        self.last_envelope_source = source
        if source == 'rollups':
            return list(self.db.execute(
                'SELECT gpu, CAST((t0 - ?) / ? AS INTEGER) AS b, min(t0) AS t0, max(t1) AS t1, sum(n) AS n, '
                'min(util_lo) AS util_lo, max(util_hi) AS util_hi, min(used_lo) AS used_lo, '
                'max(used_hi) AS used_hi, max(total) AS total FROM rollups '
                'WHERE session=? AND t1>=? AND t0<=? GROUP BY gpu,b ORDER BY gpu,b',
                (left, bucket, sid, left, right)).fetchall())
        return list(self.db.execute(
            'SELECT gpu, CAST((t - ?) / ? AS INTEGER) AS b, min(t) AS t0, max(t) AS t1, count(*) AS n, '
            'min(util) AS util_lo, max(util) AS util_hi, min(used) AS used_lo, max(used) AS used_hi, '
            'max(total) AS total FROM samples WHERE session=? AND t BETWEEN ? AND ? '
            'GROUP BY gpu, b ORDER BY gpu, b', (left, bucket, sid, left, right)).fetchall())

    def events_near(self, sid, when, half=60, limit=5):
        """The few events closest to one instant, without sorting the session."""
        # The two arms do not overlap, so one event can never be listed twice.
        query = ('SELECT * FROM (SELECT * FROM events WHERE session=? AND t BETWEEN ? AND ? '
                 'ORDER BY t DESC LIMIT ?) UNION ALL '
                 'SELECT * FROM (SELECT * FROM events WHERE session=? AND t > ? AND t <= ? '
                 'ORDER BY t ASC LIMIT ?)')
        rows = list(self.db.execute(query, (sid, when - half, when, limit, sid, when, when + half, limit)))
        found, unique = set(), []
        for row in sorted(rows, key=lambda r: (abs(r['t'] - when), r['t'])):
            if row['id'] in found:
                continue
            found.add(row['id'])
            unique.append(row)
        return unique[:limit * 2]

    def event(self, sid, t, source, kind, text, latency=None, event_key=None):
        with self.db:
            self._insert_event(sid, t, source, kind, text, latency, event_key)


class WindowCache:
    """Small bounded cache of rendered viewports, keyed by session, revision and range."""

    def __init__(self, size=12):
        self.size = max(1, size)
        self._items = OrderedDict()

    def get(self, key):
        if key in self._items:
            self._items.move_to_end(key)
            return self._items[key]
        return None

    def put(self, key, value):
        self._items[key] = value
        self._items.move_to_end(key)
        while len(self._items) > self.size:
            self._items.popitem(last=False)
        return value

    def clear(self):
        self._items.clear()

    def __len__(self):
        return len(self._items)


def parse_gpu(out):
    records = {}
    for row in csv.reader(out.splitlines(), skipinitialspace=True):
        if len(row) != 8:
            continue
        uid, bus, name, util, used, total, temp, watts = (s.strip() for s in row)
        if not uid.startswith('GPU-') or len(uid)>90 or not name:
            continue
        records[uid] = (uid, clean(bus,36), clean(name,64), number(util,0,100),
                        number(used), number(total), number(temp,-30,160), number(watts,0,2000))
    return [records[k] for k in sorted(records, key=lambda uid: (records[uid][1], uid))]


def sample_nvidia():
    try:
        p = subprocess.run(['nvidia-smi', '--query-gpu=' + GPU_FIELDS, '--format=csv,noheader,nounits'],
                           capture_output=True, text=True, errors='replace', timeout=NVIDIA_TIMEOUT, check=False)
    except FileNotFoundError:
        return [], 'nvidia-smi was not found. Install the NVIDIA driver tools to record GPUs.'
    except subprocess.TimeoutExpired:
        return [], 'NVIDIA query timed out.'
    except OSError:
        return [], 'NVIDIA tooling could not be started.'
    if p.returncode:
        return [], 'NVIDIA tooling returned an error. Check nvidia-smi in a terminal.'
    rows = parse_gpu(p.stdout)
    return (rows, None) if rows else ([], 'No readable NVIDIA GPUs were found.')


def validate_origin(url):
    u = urlsplit(url.strip())
    if (u.scheme not in ('http','https') or u.hostname not in ('127.0.0.1','::1','localhost')
        or u.username is not None or u.password is not None or u.path not in ('','/')
        or u.query or u.fragment):
        raise ValueError('Use a local server origin such as http://127.0.0.1:1234 (no path).')
    return u


def connection(origin, timeout):
    u = validate_origin(origin)
    cls = http.client.HTTPSConnection if u.scheme == 'https' else http.client.HTTPConnection
    return cls(u.hostname, u.port, timeout=timeout)


def headers(source):
    _, _, key = COLLECTORS[source]
    token = os.environ.get(key, '') if key else ''
    return {'Authorization': 'Bearer '+token} if token else {}


class ProviderError(Exception):
    pass


def check_status(resp):
    if resp.status in (401,403):
        raise ProviderError('Authorization required. Set the optional token in the launch environment.')
    if resp.status != 200:
        raise ProviderError('Endpoint returned HTTP %d.' % resp.status)


def model_names(source, content):
    if not isinstance(content, dict) or not isinstance(content.get('models'), list):
        raise ProviderError('Unexpected model response.')
    names = set()
    for x in content['models'][:512]:
        if not isinstance(x, dict):
            continue
        if source == 'LM Studio':
            instances = x.get('loaded_instances')
            if not isinstance(instances,list) or not instances:
                continue
            name = x.get('key') or x.get('display_name')
        else:
            name = x.get('name') or x.get('model')
        if isinstance(name,str) and clean(name):
            names.add(clean(name))
    return names


def poll_models(source, origin):
    conn = connection(origin, 3)
    try:
        conn.request('GET', COLLECTORS[source][1], headers=headers(source))
        resp = conn.getresponse()
        check_status(resp)
        data = resp.read(MAX_BODY+1)
        if len(data)>MAX_BODY:
            raise ProviderError('Response exceeded the telemetry size limit.')
        return model_names(source, json.loads(data))
    finally:
        conn.close()


def safe_inference_event(obj, started, elapsed):
    if not isinstance(obj, dict) or not isinstance(obj.get('kind'), str) or obj.get('kind') not in EVENT_KINDS:
        return None
    seq, stamp = obj.get('seq'), number(obj.get('timestamp_ms'),1,1e14)
    if not isinstance(seq, int) or isinstance(seq,bool) or not 0 <= seq <= (1<<63)-1 or stamp is None:
        return None
    when = stamp/1000 - started
    # The server sends a ring of prior events on reconnect. Never capture pre-session activity.
    if when < 0 or when > elapsed+2:
        return None
    model = obj.get('model')
    model = clean(model,100) if isinstance(model,str) else ''
    details = EVENT_KINDS[obj['kind']] + (f' · {model}' if model else '')
    return (min(when,elapsed), obj['kind'], details, number(obj.get('latency_ms'),0,86_400_000),
            f'{int(stamp)}:{seq}:{obj["kind"]}')


@dataclass(frozen=True)
class Setup:
    interval: float = 2
    services: tuple = ()


class Recorder:
    def __init__(self, db_path, name, setup, gpu_sampler=sample_nvidia):
        if not 0.5 <= setup.interval <= 30:
            raise ValueError('Use a sampling interval between 0.5 and 30 seconds.')
        if len(setup.services)>3 or len(dict(setup.services)) != len(setup.services):
            raise ValueError('Invalid provider selection.')
        for source, origin in setup.services:
            if source not in COLLECTORS: raise ValueError('Unknown provider.')
            validate_origin(origin)
        self.db_path, self.setup, self.gpu_sampler = db_path, setup, gpu_sampler
        self.stop_event, self.done = threading.Event(), threading.Event()
        self.started_wall, self.started_mono = time.time(), time.monotonic()
        self.stopped_at = None
        self.error = None
        self.live_connection = None
        self.coverage_gap = max(3 * setup.interval, 5.0)
        self.worker_names = ['NVIDIA'] + [s for s, _ in setup.services]
        store = Store(db_path)
        try:
            self.sid = store.start(name, self.started_wall, setup.interval, sources=[s for s,_ in setup.services])
        except Exception:
            store.close()
            raise
        # One writer owns the connection from here on. Collectors only queue jobs.
        self.writer = Writer(store)
        for source in self.worker_names:
            self.writer.state(self.sid, source, 'starting')
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def elapsed(self):
        return max(0, (self.stopped_at if self.stopped_at is not None else time.monotonic()) - self.started_mono)

    def stop(self):
        if self.stopped_at is None:
            self.stopped_at = time.monotonic()
        self.stop_event.set()
        # Unblock an idle SSE read without affecting the player or gateway itself.
        conn = self.live_connection
        sock = getattr(conn, 'sock', None)
        if sock is not None:
            try: sock.shutdown(2)
            except OSError: pass

    def guard(self, name, fn, *args):
        """A broken collector is recorded against its own source, not the capture."""
        try:
            fn(*args)
        except Exception as e:
            self.writer.state(self.sid, name, 'error', str(e))

    def run(self):
        workers = [('NVIDIA', threading.Thread(target=self.guard,
                                               args=('NVIDIA', self.gpu_loop), daemon=True))]
        for source, origin in self.setup.services:
            fn = self.temu_loop if source == 'Temu Borg' else self.models_loop
            workers.append((source, threading.Thread(target=self.guard,
                                                     args=(source, fn, source, origin), daemon=True)))
        for _, worker in workers: worker.start()
        try:
            self.stop_event.wait(MAX_SECONDS)
            self.stop()
            # Every collector shares one deadline, so one stuck provider cannot hold
            # the saved capture hostage for 21 s per source.
            deadline = time.monotonic() + WORKER_STOP_SECONDS
            for _, worker in workers:
                worker.join(max(0.0, deadline - time.monotonic()))
            lagging = [name for name, worker in workers if worker.is_alive()]
            for name in lagging:
                self.writer.state(self.sid, name, 'partial', 'collector did not stop in time')
            self.writer.finish(self.sid, self.elapsed(), self.writer.drops, lagging)
            if not self.writer.close(8.0):
                self.error = self.error or 'The capture was not written completely.'
            elif self.writer.failed is not None:
                self.error = clean(self.writer.failed, 180)
        except Exception as e:
            self.error = clean(e,180)
        finally:
            self.done.set()

    def gpu_loop(self):
        last_error, state = None, None
        while not self.stop_event.is_set():
            begin = time.monotonic()
            rows, error = self.gpu_sampler()
            if self.stop_event.is_set(): break
            t = self.elapsed()
            if rows:
                if not self.writer.samples(self.sid, t, rows, self.coverage_gap):
                    self.writer.state(self.sid, 'NVIDIA', 'lagging', 'writer queue was full')
                if state != 'ok':
                    self.writer.state(self.sid, 'NVIDIA', 'ok')
                    if state == 'error':
                        self.writer.event(self.sid, t, 'NVIDIA', 'online', 'GPU readings resumed')
                    state = 'ok'
            if error and error != last_error:
                self.writer.event(self.sid, t, 'NVIDIA', 'unavailable', error)
                self.writer.state(self.sid, 'NVIDIA', 'error', error)
                state = 'error'
            last_error = error
            self.stop_event.wait(max(0,self.setup.interval-(time.monotonic()-begin)))

    def models_loop(self, source, origin):
        previous, last_error, state = None, None, None
        while not self.stop_event.is_set():
            try:
                current = poll_models(source,origin)
                if self.stop_event.is_set(): break
                t = self.elapsed()
                if previous is None or last_error:
                    self.writer.event(self.sid,t,source,'online','Connected · '+('loaded: '+', '.join(sorted(current)) if current else 'no models loaded'))
                else:
                    for name in sorted(current - previous):
                        self.writer.event(self.sid,t,source,'model_load','Model loaded · '+name)
                    for name in sorted(previous - current):
                        self.writer.event(self.sid,t,source,'model_unload','Model unloaded · '+name)
                if state != 'ok':
                    self.writer.state(self.sid, source, 'ok')
                    state = 'ok'
                previous, last_error = current, None
            except (OSError, ValueError, http.client.HTTPException, ProviderError) as e:
                message = str(e) if isinstance(e,ProviderError) else 'Local model API unreachable or returned invalid data.'
                if not self.stop_event.is_set() and message != last_error:
                    self.writer.event(self.sid,self.elapsed(),source,'unavailable',message)
                if state != 'error':
                    self.writer.state(self.sid, source, 'error', message)
                    state = 'error'
                last_error = message
            self.stop_event.wait(3)

    def temu_loop(self, source, origin):
        last_error, delay, state = None, 1, None
        while not self.stop_event.is_set():
            conn = connection(origin,18)
            self.live_connection = conn
            try:
                conn.request('GET', COLLECTORS[source][1], headers={**headers(source),'Accept':'text/event-stream'})
                resp = conn.getresponse()
                check_status(resp)
                if 'text/event-stream' not in resp.getheader('Content-Type','').lower():
                    raise ProviderError('This endpoint does not expose Temu Borg’s event stream.')
                if not self.stop_event.is_set():
                    self.writer.event(self.sid,self.elapsed(),source,'online','Connected to inference event stream')
                    self.writer.state(self.sid, source, 'ok')
                    state = 'ok'
                last_error, delay = None, 1
                while not self.stop_event.is_set():
                    line = resp.readline(MAX_LINE+1)
                    if not line: raise ProviderError('Inference stream disconnected; reconnecting.')
                    if len(line)>MAX_LINE: raise ProviderError('Event exceeded the telemetry size limit.')
                    if not line.startswith(b'data:'): continue
                    try: event = safe_inference_event(json.loads(line[5:]),self.started_wall,self.elapsed())
                    except (UnicodeError,ValueError,TypeError): continue
                    if event and not self.stop_event.is_set():
                        t,kind,msg,latency,key = event
                        self.writer.event(self.sid,t,source,kind,msg,latency,key)
            except (OSError, ValueError, http.client.HTTPException, ProviderError) as e:
                message = str(e) if isinstance(e, ProviderError) else 'Inference stream unavailable; reconnecting.'
                if not self.stop_event.is_set() and message!=last_error:
                    self.writer.event(self.sid,self.elapsed(),source,'unavailable',message)
                if state != 'error':
                    self.writer.state(self.sid, source, 'error', message)
                    state = 'error'
                last_error = message
            finally:
                conn.close()
                self.live_connection = None
            self.stop_event.wait(delay)
            delay = min(delay*2, 12)


def capture_status(store, sid):
    """Headless result: 0 healthy, 4 partial evidence, 5 no measurement, 1 failure."""
    session = store.session(sid)
    if session is None or session['end'] is None:
        return 1
    samples = store.db.execute('SELECT count(*) FROM samples WHERE session=?', (sid,)).fetchone()[0]
    if not samples:
        return 5
    states = store.source_states(sid)
    for row in states:
        if row['state'] not in ('ok', 'stopped') or (row['drops'] or 0):
            return 4
    return 0


def source_summary(store, sid):
    """One honest line per source for the CLI and the desktop status bar."""
    lines = []
    for row in store.source_states(sid):
        parts = [row['source'], row['state']]
        if row['state'] == 'error' and row['detail']:
            parts.append('(' + row['detail'] + ')')
        if row['samples']:
            parts.append('%d samples' % row['samples'])
        if row['events']:
            parts.append('%d events' % row['events'])
        if row['drops']:
            parts.append('%d dropped' % row['drops'])
        lines.append(' '.join(parts))
    return lines


def add_demo(store):
    ident = store.start('Dual RTX 3050 example',time.time(),1,True,('LM Studio','Temu Borg'))
    for t in range(121):
        for i in range(2):
            phase = (12<=t<64 or 79<=t<=107) if i==0 else (30<=t<96)
            util = (75 + 18*math.sin(t*.32)) if phase else (5 + 4*math.sin(t*.19))
            used = (2100 if phase else 480) if i==0 else (5400 if t>=26 and t<99 else 40)
            if i==1 and 64<=t<=72: used=6040
            bus = ('00000000:01:00.0','00000000:05:00.0')[i]
            store.write_readings(ident,t,[(f'GPU-demo{i}',bus,'RTX 3050',util,used,6144,31+util*.32,8+util*.5)])
    for t,src,kind,txt,lat in [
        (0,'Session','marker','SYNTHETIC · example data, not your computer',None),
        (12,'Session','marker','Graphics workload starts on PCI 01:00.0',None),
        (26,'LM Studio','model_load','Model loaded · example-q4',None),
        (31,'Temu Borg','inference_dispatch','Request dispatched · example-q4',None),
        (34,'Temu Borg','inference_complete','Request completed · example-q4',3000),
        (64,'Temu Borg','inference_dispatch','Request dispatched · example-q4',None),
        (66,'Session','marker','Example: AI card nears its VRAM limit',None),
        (72,'Temu Borg','inference_complete','Request completed · example-q4',8000),
        (79,'Session','marker','Graphics and AI are both active',None),
        (99,'LM Studio','model_unload','Model unloaded · example-q4',None),
        (120,'Session','stop','End of example',None),
    ]: store.event(ident,t,src,kind,txt,lat)
    for source in ('NVIDIA', 'Session', 'LM Studio', 'Temu Borg'):
        store.note_source(ident, source, 'stopped')
    store._close_sources(ident, {})
    store.finish(ident,120)
    return ident


def bucket_series(points, left, right, pixels, gap):
    """Keep extremes and gaps while bounding drawing work to the viewport."""
    chunks, segment, bucket, idx, prev = [], [], [], None, None
    def flush():
        if bucket:
            values = [bucket[0],min(bucket,key=lambda p:p[1]),max(bucket,key=lambda p:p[1]),bucket[-1]]
            segment.extend(sorted(set(values)))
            bucket.clear()
    for x,y in points:
        if y is None or (prev is not None and x-prev>gap):
            flush()
            if segment: chunks.append(segment)
            segment, idx = [], None
        prev = x
        if y is None: continue
        n = int((x-left)/max(right-left,.001)*pixels)
        if n!=idx:
            flush()
            idx = n
        bucket.append((x,y))
    flush()
    if segment: chunks.append(segment)
    return chunks


def export_csv(store,sid,path):
    session = store.session(sid)
    if not session: raise ValueError('Session not found.')
    path = Path(path)
    if path.resolve() in {Path(str(store.path.resolve())+suffix) for suffix in ('','-wal','-shm')}:
        raise ValueError('Choose a different filename from the session database.')
    tmp = path.with_name('.'+path.name+'.tmp-'+os.urandom(6).hex())
    def safe(s):
        if isinstance(s,str) and s.lstrip().startswith(('=','+','-','@','\t','\r')):
            return "'"+s
        return s
    try:
        fd = os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w',newline='',encoding='utf-8') as f:
            w = csv.writer(f)
            w.writerow(['session','synthetic','seconds','type','source','gpu_uuid','pci_bus','gpu_name',
                        'gpu_percent','vram_used_mib','vram_total_mib','temperature_c','power_w','event','detail','duration_ms'])
            reads, events = store.readings(sid), store.events(sid)
            merged = [(r['t'],0,r) for r in reads]+[(r['t'],1,r) for r in events]
            for t,k,r in sorted(merged,key=lambda x:(x[0],x[1])):
                row = ([session['name'],session['demo'],f'{t:.3f}','gpu','NVIDIA',r['gpu'],r['bus'],r['name'],
                        r['util'],r['used'],r['total'],r['temp'],r['watts'],'','',''] if k==0 else
                       [session['name'],session['demo'],f'{t:.3f}','event',r['source'],'','','','','','','','',
                        r['kind'],r['text'],r['latency']])
                w.writerow([safe(c) for c in row])
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)
