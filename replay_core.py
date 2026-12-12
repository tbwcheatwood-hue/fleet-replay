"""Fleet Replay's local, read-only collectors and SQLite session store."""
from __future__ import annotations

import csv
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

VERSION = '0.1.0'
GPU_FIELDS = 'uuid,pci.bus_id,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw'
MAX_BODY = 1_000_000
MAX_LINE = 512_000
MAX_SECONDS = 8 * 60 * 60
COLLECTORS = {
    'LM Studio': (1234, '/api/v1/models', 'FLEET_REPLAY_LM_STUDIO_TOKEN'),
    'Ollama': (11434, '/api/ps', None),
    'Temu Borg': (5173, '/api/swarm/tail', 'FLEET_REPLAY_TEMU_TOKEN'),
}
NVIDIA_TIMEOUT = 2.5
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
        self.db = sqlite3.connect(self.path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript(SCHEMA)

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
            self.db.execute('UPDATE sessions SET end=?,duration=? WHERE id=?',
                            (time.time(), max(duration, 0), sid))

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

    def write_readings(self, sid, t, records):
        with self.db:
            self.db.executemany('INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?)',
                                [(sid, t, *r) for r in records])

    def event(self, sid, t, source, kind, text, latency=None, event_key=None):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO events(session,t,source,kind,text,latency,event_key) VALUES (?,?,?,?,?,?,?)',
                            (sid, max(t,0), source, kind, clean(text,240), latency, event_key))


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
        store = Store(db_path)
        try:
            self.sid = store.start(name, self.started_wall, setup.interval, sources=[s for s,_ in setup.services])
        finally:
            store.close()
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

    def fail(self, error):
        self.error = clean(error,180)
        self.stop()

    def guard(self, fn, *args):
        try: fn(*args)
        except Exception as e: self.fail(e)

    def run(self):
        workers = [threading.Thread(target=self.guard, args=(self.gpu_loop,), daemon=True)]
        for source, origin in self.setup.services:
            fn = self.temu_loop if source == 'Temu Borg' else self.models_loop
            workers.append(threading.Thread(target=self.guard, args=(fn,source,origin), daemon=True))
        for worker in workers: worker.start()
        try:
            self.stop_event.wait(MAX_SECONDS)
            self.stop()
            for worker in workers: worker.join(21)
            store = Store(self.db_path)
            try:
                store.event(self.sid,self.elapsed(),'Session','stop','Recording stopped')
                store.finish(self.sid,self.elapsed())
            finally: store.close()
        except Exception as e:
            self.error = clean(e,180)
        finally:
            self.done.set()

    def gpu_loop(self):
        store = Store(self.db_path)
        last_error = None
        try:
            while not self.stop_event.is_set():
                begin = time.monotonic()
                rows, error = self.gpu_sampler()
                if self.stop_event.is_set(): break
                t = self.elapsed()
                if rows:
                    store.write_readings(self.sid,t,rows)
                if error and error != last_error:
                    store.event(self.sid,t,'NVIDIA','unavailable',error)
                elif not error and last_error:
                    store.event(self.sid,t,'NVIDIA','online','GPU readings resumed')
                last_error = error
                self.stop_event.wait(max(0,self.setup.interval-(time.monotonic()-begin)))
        finally:
            store.close()

    def models_loop(self, source, origin):
        store = Store(self.db_path)
        previous, last_error = None, None
        try:
            while not self.stop_event.is_set():
                try:
                    current = poll_models(source,origin)
                    if self.stop_event.is_set(): break
                    t = self.elapsed()
                    if previous is None or last_error:
                        store.event(self.sid,t,source,'online','Connected · '+('loaded: '+', '.join(sorted(current)) if current else 'no models loaded'))
                    else:
                        for name in sorted(current - previous):
                            store.event(self.sid,t,source,'model_load','Model loaded · '+name)
                        for name in sorted(previous - current):
                            store.event(self.sid,t,source,'model_unload','Model unloaded · '+name)
                    previous, last_error = current, None
                except (OSError, ValueError, http.client.HTTPException, ProviderError) as e:
                    message = str(e) if isinstance(e,ProviderError) else 'Local model API unreachable or returned invalid data.'
                    if not self.stop_event.is_set() and message != last_error:
                        store.event(self.sid,self.elapsed(),source,'unavailable',message)
                    last_error = message
                self.stop_event.wait(3)
        finally: store.close()

    def temu_loop(self, source, origin):
        store = Store(self.db_path)
        last_error, delay = None, 1
        try:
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
                        store.event(self.sid,self.elapsed(),source,'online','Connected to inference event stream')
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
                            store.event(self.sid,t,source,kind,msg,latency,key)
                except (OSError, ValueError, http.client.HTTPException, ProviderError) as e:
                    message = str(e) if isinstance(e, ProviderError) else 'Inference stream unavailable; reconnecting.'
                    if not self.stop_event.is_set() and message!=last_error:
                        store.event(self.sid,self.elapsed(),source,'unavailable',message)
                    last_error = message
                finally:
                    conn.close()
                    self.live_connection = None
                self.stop_event.wait(delay)
                delay = min(delay*2, 12)
        finally: store.close()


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
