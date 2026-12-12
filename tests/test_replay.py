import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sqlite3
import tempfile
import threading
import time
import unittest

from ingest import Writer
from replay_core import (Recorder, SCHEMA_VERSION, SchemaTooNew, Setup, Store, WindowCache, add_demo,
                         bucket_series, capture_status, export_csv, model_names, parse_gpu,
                         safe_inference_event, validate_origin)

# The exact v0.1.0 (commit a45570e) schema, used to prove old captures still open.
V01_SCHEMA = """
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


class ReplayTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/'fleet.sqlite'
        self.s=Store(self.path)

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def test_two_same_named_cards_stable_pci_and_missing_values(self):
        csv='GPU-b, 00000000:05:00.0, NVIDIA GeForce RTX 3050, 0, 2, 6144, 32, [N/A]\nGPU-a, 00000000:01:00.0, NVIDIA GeForce RTX 3050, 99, 6000, 6144, 41, 68'
        rows=parse_gpu(csv)
        self.assertEqual([r[0] for r in rows],['GPU-a','GPU-b'])
        self.assertEqual(rows[1][3],0)
        self.assertIsNone(rows[1][-1])
        self.assertEqual(parse_gpu('invalid'),[])

    def test_sampler_peak_and_gap_stay_visible(self):
        seg=bucket_series([(0,0),(.01,99),(.02,2),(.03,1),(.5,None),(4,45),(8,50)],0,9,4,1)
        self.assertIn((.01,99),seg[0])
        self.assertEqual(seg[1:], [[(4,45)],[(8,50)]])

    def test_temu_filters_prompt_history_and_unexpected_events(self):
        sample={'seq':12,'timestamp_ms':101000,'kind':'inference_complete','model':'qwen','latency_ms':750,
                'prompt':'private','stderr':'private','message':'private'}
        val=safe_inference_event(sample,100,2)
        self.assertEqual(val[:4],(1,'inference_complete','Request completed · qwen',750))
        self.assertNotIn('private',str(val))
        self.assertIsNone(safe_inference_event(sample,102,2))
        self.assertIsNone(safe_inference_event(dict(sample,kind=['MCP']),100,2))

    def test_endpoints_and_loaded_models(self):
        validate_origin('http://127.0.0.1:1234')
        validate_origin('https://[::1]:1234')
        for value in ('https://example.com','http://127.0.0.1@example.com','http://localhost/else',
                      'http://user@localhost','http://localhost?secret=1','ftp://localhost'):
            with self.assertRaises(ValueError): validate_origin(value)
        self.assertEqual(model_names('LM Studio',{'models':[{'key':'loaded','loaded_instances':[{}]},
                                                            {'key':'downloaded','loaded_instances':[]}]}),{'loaded'})
        self.assertEqual(model_names('Ollama',{'models':[{'name':'running'}]}),{'running'})

    def test_saved_demo_and_export(self):
        sid=add_demo(self.s)
        self.assertEqual(self.s.session(sid)['demo'],1)
        self.assertEqual(len(self.s.readings(sid)),242)
        self.s.event(sid,121,'Session','marker','=SAFE-TEST')
        output=self.path.with_suffix('.csv')
        export_csv(self.s,sid,output)
        self.assertIn("'=SAFE-TEST",output.read_text())
        self.assertIn('inference_complete',output.read_text())
        self.assertEqual(os.stat(output).st_mode & 0o777,0o600)
        with self.assertRaises(ValueError): export_csv(self.s,sid,self.path)

    def test_record_gpu_and_local_http_and_temu_end_to_end(self):
        touched=[]
        class Fixture(BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def log_message(self,*args): pass
            def do_GET(self):
                path=self.path
                touched.append(path)
                if path=='/api/swarm/tail':
                    event={'seq':42,'timestamp_ms':time.time_ns()//1_000_000,'kind':'inference_complete',
                           'model':'fixture','latency_ms':900,'stdout':'PRIVATE-CONTENT'}
                    self.send_response(200)
                    self.send_header('Content-Type','text/event-stream')
                    self.send_header('Connection','close')
                    self.end_headers()
                    line=('data: '+json.dumps(event)+'\n\n').encode()
                    self.wfile.write(line+line)
                    self.wfile.flush()
                elif path=='/api/v1/models':
                    body=json.dumps({'models':[{'key':'fixture lm','loaded_instances':[{}]}]}).encode()
                    self.send_response(200)
                    self.send_header('Content-Length',str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif path=='/api/ps':
                    body=b'{"models":[{"name":"fixture ollama"}]}'
                    self.send_response(200)
                    self.send_header('Content-Length',str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_error(404)
        server=ThreadingHTTPServer(('127.0.0.1',0),Fixture)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        origin=f'http://127.0.0.1:{server.server_port}'
        def fake_gpu():
            return [('GPU-a','01:00.0','3050',8,192,6144,36,12),
                    ('GPU-b','05:00.0','3050',41,5200,6144,49,38)],None
        rec=Recorder(self.path,'real recorder over fixtures',Setup(.5,(('Temu Borg',origin),('LM Studio',origin),('Ollama',origin))),fake_gpu)
        try:
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                events=self.s.events(rec.sid)
                if {e['source'] for e in events}=={'Temu Borg','LM Studio','Ollama'} and any(e['kind']=='inference_complete' for e in events):
                    break
                time.sleep(.03)
            self.assertEqual(rec.error,None)
        finally:
            rec.stop()
            self.assertTrue(rec.done.wait(5))
            server.shutdown()
            server.server_close()
        events=self.s.events(rec.sid)
        self.assertTrue(self.s.session(rec.sid)['end'])
        self.assertGreaterEqual(len(self.s.readings(rec.sid)),2)
        self.assertEqual(sum(e['kind']=='inference_complete' for e in events),1)
        self.assertTrue(any(e['latency']==900 for e in events))
        self.assertTrue(any('fixture lm' in e['text'] for e in events))
        self.assertTrue(any('fixture ollama' in e['text'] for e in events))
        self.assertNotIn('PRIVATE-CONTENT',str([tuple(e) for e in events]))
        self.assertEqual(set(touched),{'/api/swarm/tail','/api/v1/models','/api/ps'})
        # The writer records stable device identity for the GUI's lane list.
        self.assertEqual([(d['gpu'], d['bus']) for d in self.s.devices(rec.sid)],
                         [('GPU-a', '01:00.0'), ('GPU-b', '05:00.0')])


def load_capture_tool():
    import importlib.util
    path = Path(__file__).resolve().parents[1] / 'tools' / 'capture_window.py'
    spec = importlib.util.spec_from_file_location('capture_window_tool', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CaptureToolTest(unittest.TestCase):
    """The screenshot crop must survive 100 %, 125 % and 200 % scaling."""

    BOX = (410, 145, 1100, 800)

    def painted(self, scale, screen_pixels):
        from PIL import Image
        size = (round(1600 * scale), round(1000 * scale))
        image = Image.new('RGB', size, (190, 30, 30))
        rect = (round(self.BOX[0] * scale), round(self.BOX[1] * scale),
                round((self.BOX[0] + self.BOX[2]) * scale),
                round((self.BOX[1] + self.BOX[3]) * scale))
        image.paste((11, 16, 24), rect)
        ax = rect[2] - round(320 * scale)
        ay = rect[1] + round(40 * scale)
        image.paste((0x6e, 0xeb, 0xdc), (ax, ay, ax + round(80 * scale), ay + round(24 * scale)))
        return image, rect, size

    def test_crop_finds_the_window_at_every_scale(self):
        tool = load_capture_tool()
        for scale in (1.0, 1.25, 2.0):
            image, rect, _ = self.painted(scale, 1600)
            # Tk reports logical pixels: the box is unscaled, the screen is 1600.
            self.assertEqual(tool.choose_rect(image, self.BOX, (1600,)), rect,
                             'logical pixels at %s scaling' % scale)
            # Tk reports physical pixels: box and screen are both already scaled.
            box = tuple(round(value * scale) for value in self.BOX)
            screen = round(1600 * scale)
            chosen = tool.choose_rect(image, box, (screen,))
            # A box is a point plus a size, so the far edge may differ by 1 px.
            for got, want in zip(chosen, rect):
                self.assertLessEqual(abs(got - want), 1,
                                     'physical pixels at %s scaling: %s vs %s' % (scale, chosen, rect))

    def test_a_crop_that_leaves_the_image_is_rejected(self):
        tool = load_capture_tool()
        image, _, _ = self.painted(1.0, 1600)
        self.assertEqual(tool.candidate_rects((1500, 900, 1100, 800), image.size, (1600,)), [])
        self.assertIsNone(tool.choose_rect(image, (1500, 900, 1100, 800), (1600,)))

    def test_the_crop_holds_the_app_colour_and_not_the_desktop(self):
        tool = load_capture_tool()
        image, rect, _ = self.painted(1.0, 1600)
        self.assertTrue(tool.looks_like_app(image, rect))
        self.assertFalse(tool.looks_like_app(image, (10, 10, 600, 400)))


class PhaseATest(unittest.TestCase):
    """Schema ledger, v0.1 compatibility and the bounded viewport seam."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def make_v01(self, name='old.sqlite3'):
        path = self.dir / name
        db = sqlite3.connect(path)
        db.executescript(V01_SCHEMA)
        db.execute("INSERT INTO sessions(name,start,end,duration,interval,demo,sources) "
                   "VALUES('v0.1 capture',10.0,20.0,10.0,2.0,0,'')")
        db.execute("INSERT INTO samples VALUES(1,0.0,'GPU-a','00000000:01:00.0','RTX 3050',10,100,6144,30,9)")
        db.execute("INSERT INTO samples VALUES(1,2.0,'GPU-a','00000000:01:00.0','RTX 3050',90,5900,6144,44,61)")
        db.execute("INSERT INTO events(session,t,source,kind,text) VALUES(1,1.0,'Session','marker','old note')")
        db.commit()
        db.close()
        return path

    def test_v01_capture_opens_migrates_and_keeps_every_row(self):
        path = self.make_v01()
        store = Store(path)
        try:
            self.assertEqual(store.schema_version, SCHEMA_VERSION)
            self.assertEqual(store.session(1)['name'], 'v0.1 capture')
            readings = store.readings(1)
            self.assertEqual(len(readings), 2)
            self.assertEqual(readings[1]['util'], 90)
            self.assertEqual(len(store.events(1)), 1)
            devices = store.devices(1)
            self.assertEqual([(d['gpu'], d['bus']) for d in devices], [('GPU-a', '00000000:01:00.0')])
            rollups = store.db.execute('SELECT bucket,n,util_hi FROM rollups WHERE session=1').fetchall()
            self.assertEqual([(r['bucket'], r['n'], r['util_hi']) for r in rollups], [(0, 2, 90)])
            self.assertTrue(store.rollups_cover(1, 0, 2))
            states = {r['source']: r for r in store.source_states(1)}
            self.assertEqual(states['NVIDIA']['samples'], 2)
            self.assertEqual(states['Session']['events'], 1)
            cover = store.coverage(1)
            self.assertEqual((cover[0]['lo'], cover[0]['hi'], cover[0]['samples']), (0.0, 2.0, 2))
            self.assertIsNotNone(store.backup_path)
            self.assertTrue(store.backup_path.exists())
            self.assertEqual(os.stat(store.backup_path).st_mode & 0o777, 0o600)
            copy = sqlite3.connect(store.backup_path)
            try:
                self.assertEqual(copy.execute('SELECT count(*) FROM samples').fetchone()[0], 2)
                self.assertEqual(copy.execute("SELECT count(*) FROM sqlite_master WHERE name='meta'").fetchone()[0], 0)
            finally:
                copy.close()
            add_demo(store)
            self.assertEqual(store.session(2)['demo'], 1)
        finally:
            store.close()
        again = Store(path)
        try:
            self.assertEqual(again.schema_version, SCHEMA_VERSION)
            self.assertIsNone(again.backup_path)
            self.assertEqual(len(again.readings(1)), 2)
        finally:
            again.close()

    def test_future_schema_is_refused_without_touching_data(self):
        path = self.make_v01('future.sqlite3')
        db = sqlite3.connect(path)
        db.executescript("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);")
        db.execute("INSERT INTO meta VALUES('schema_version','99')")
        db.commit()
        db.close()
        with self.assertRaises(SchemaTooNew):
            Store(path)
        db = sqlite3.connect(path)
        try:
            self.assertEqual(db.execute('SELECT count(*) FROM samples').fetchone()[0], 2)
        finally:
            db.close()

    def test_window_is_bounded_and_indexed(self):
        path = self.dir / 'window.sqlite3'
        store = Store(path)
        try:
            sid = add_demo(store)
            rows, truncated = store.window(sid, 0, 120)
            self.assertEqual(len(rows), 242)
            self.assertFalse(truncated)
            rows, truncated = store.window(sid, 0, 120, limit=10)
            self.assertEqual(len(rows), 10)
            self.assertTrue(truncated)
            self.assertEqual(store.last_sample(sid), 120)
            plan = store.db.execute('EXPLAIN QUERY PLAN SELECT * FROM samples WHERE session=? '
                                    'AND t BETWEEN ? AND ? ORDER BY t', (sid, 0, 30)).fetchall()
            self.assertIn('INDEX', ' '.join(row[3] for row in plan).upper())
            env = store.envelope(sid, 0, 120, 20)
            self.assertTrue(env)
            self.assertLessEqual(len(env), 2 * 7)
            for row in env:
                self.assertLessEqual(row['util_lo'], row['util_hi'])
                self.assertGreaterEqual(row['n'], 1)
            events, more = store.events_window(sid, 0, 120)
            self.assertFalse(more)
            self.assertTrue(events)
        finally:
            store.close()

    def test_long_session_is_capped_by_pixels_and_keeps_its_spike(self):
        path = self.dir / 'long.sqlite3'
        store = Store(path)
        try:
            sid = store.start('eight hours', time.time(), 2)
            buses = ('00000000:01:00.0', '00000000:05:00.0')
            rows = []
            for t in range(0, 28801, 2):
                rows.append((sid, float(t), 'GPU-a', buses[0], 'RTX 3050', 5, 100, 6144, 30, 9))
                rows.append((sid, float(t), 'GPU-b', buses[1], 'RTX 3050', 40, 3000, 6144, 45, 30))
            rows.append((sid, 18001.0, 'GPU-a', buses[0], 'RTX 3050', 99, 6100, 6144, 72, 130))
            store.db.executemany('INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?)', rows)
            store.db.executemany('INSERT OR IGNORE INTO devices(session,gpu,bus,name) VALUES (?,?,?,?)',
                                 [(sid, 'GPU-a', buses[0], 'RTX 3050'), (sid, 'GPU-b', buses[1], 'RTX 3050')])
            store.db.commit()
            pixels = 900
            window, truncated = store.window(sid, 0, 28800, limit=max(64, pixels * 2))
            self.assertTrue(truncated)
            self.assertEqual(len(window), pixels * 2)
            envelope = store.envelope(sid, 0, 28800, 28800 / pixels)
            self.assertLessEqual(len(envelope), pixels * 2 + 4)
            self.assertLess(len(envelope), len(rows) / 4)
            self.assertEqual(max(r['util_hi'] for r in envelope), 99)
            self.assertEqual(max(r['watts'] if 'watts' in r.keys() else 0 for r in envelope), 0)
            self.assertEqual(len(store.devices(sid)), 2)
        finally:
            store.close()

    def test_rollups_stay_exact_after_each_write(self):
        path = self.dir / 'roll.sqlite3'
        store = Store(path)
        try:
            sid = store.start('rollups', time.time(), 2)
            for t, util in ((0, 10), (2, 20), (4, 30)):
                store.write_readings(sid, float(t), [('GPU-a', '00000000:01:00.0', '3050', util, 100, 6144, 30, 9)])
            store.write_readings(sid, 20.0, [('GPU-a', '00000000:01:00.0', '3050', 60, 100, 6144, 31, 10)])
            rows = store.db.execute('SELECT bucket,n,util_lo,util_hi FROM rollups WHERE session=? ORDER BY bucket',
                                    (sid,)).fetchall()
            self.assertEqual([(r['bucket'], r['n']) for r in rows], [(0, 3), (2, 1)])
            self.assertEqual((rows[0]['util_lo'], rows[0]['util_hi']), (10, 30))
            store.write_readings(sid, 2.0, [('GPU-a', '00000000:01:00.0', '3050', 77, 120, 6144, 35, 12)])
            rows = store.db.execute('SELECT bucket,n,util_lo,util_hi FROM rollups WHERE session=? ORDER BY bucket',
                                    (sid,)).fetchall()
            self.assertEqual(rows[0]['n'], 3)
            self.assertEqual(rows[0]['util_hi'], 77)
            self.assertEqual(store.rebuild_rollups(sid), 2)
            self.assertEqual(store.db.execute('SELECT sum(n) FROM rollups WHERE session=?',
                                              (sid,)).fetchone()[0], 4)
        finally:
            store.close()

    def test_wide_view_reads_rollups_and_falls_back_when_it_cannot(self):
        path = self.dir / 'wide.sqlite3'
        store = Store(path)
        try:
            sid = store.start('wide', time.time(), 2)
            rows, buses = [], ('00000000:01:00.0', '00000000:05:00.0')
            for t in range(0, 28801, 2):
                rows.append((sid, float(t), 'GPU-a', buses[0], 'RTX 3050', 5, 100, 6144, 30, 9))
                rows.append((sid, float(t), 'GPU-b', buses[1], 'RTX 3050', 40, 3000, 6144, 45, 30))
            rows.append((sid, 18001.0, 'GPU-a', buses[0], 'RTX 3050', 99, 6100, 6144, 72, 130))
            store.db.executemany('INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?)', rows)
            store.db.commit()
            self.assertEqual(store.rebuild_rollups(sid), 2881 * 2)
            wide = store.envelope(sid, 0, 28800, 32)
            self.assertEqual(store.last_envelope_source, 'rollups')
            raw = store.envelope(sid, 0, 28800, 32, source='samples')
            self.assertEqual(len(wide), len(raw))
            self.assertEqual(max(r['util_hi'] for r in wide), 99)
            self.assertEqual(max(r['util_hi'] for r in raw), 99)
            self.assertLessEqual(len(wide), 900 * 2 + 4)
            store.envelope(sid, 0, 20, 1)
            self.assertEqual(store.last_envelope_source, 'samples')
            # A view wider than the capture is clamped to the recorded window, not invented.
            beyond = store.envelope(sid, 0, 40000, 32)
            self.assertEqual(store.last_envelope_source, 'rollups')
            self.assertEqual(beyond, wide)
            # No rollup rows at all means the raw samples answer the query.
            bare = store.start('bare', time.time(), 2)
            store.db.execute("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (bare, 0.0, 'GPU-a', 'b', 'n', 5, 100, 6144, 30, 9))
            store.db.commit()
            store.envelope(bare, 0, 100, 10)
            self.assertEqual(store.last_envelope_source, 'samples')
        finally:
            store.close()

    def test_rollups_keep_a_gap_a_gap(self):
        path = self.dir / 'gap.sqlite3'
        store = Store(path)
        try:
            sid = store.start('gap', time.time(), 2)
            rows = [(sid, float(t), 'GPU-a', 'b', 'n', 7, 100, 6144, 30, 9) for t in range(0, 9, 2)]
            rows += [(sid, float(t), 'GPU-a', 'b', 'n', 8, 100, 6144, 30, 9) for t in range(100, 109, 2)]
            rows.append((sid, 104.0, 'GPU-a', 'b', 'n', 99, 6100, 6144, 70, 120))
            store.db.executemany('INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?)', rows)
            store.db.commit()
            store.rebuild_rollups(sid)
            env = store.envelope(sid, 0, 120, 10)
            self.assertEqual(store.last_envelope_source, 'rollups')
            self.assertEqual(sorted(r['b'] for r in env), [0, 10])
            self.assertNotIn(5, [r['b'] for r in env])
            self.assertEqual(max(r['util_hi'] for r in env), 99)
        finally:
            store.close()

    def test_stop_finalises_while_one_provider_never_answers(self):
        import socket
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        held = []

        def hold():
            try:
                conn, _ = listener.accept()
                held.append(conn)
                time.sleep(30)
            except OSError:
                pass
        threading.Thread(target=hold, daemon=True).start()
        path = self.dir / 'hung.sqlite3'
        origin = 'http://127.0.0.1:%d' % listener.getsockname()[1]
        rec = Recorder(path, 'hung provider', Setup(0.5, (('Temu Borg', origin),)),
                       lambda: ([], None))
        try:
            time.sleep(0.8)
            started = time.monotonic()
            rec.stop()
            self.assertTrue(rec.done.wait(12))
            self.assertLess(time.monotonic() - started, 10)
            store = Store(path)
            try:
                self.assertIsNotNone(store.session(rec.sid)['end'])
                kinds = [e['kind'] for e in store.events(rec.sid)]
                self.assertIn('stop', kinds)
            finally:
                store.close()
        finally:
            listener.close()
            for conn in held:
                conn.close()

    def test_writer_queue_is_bounded_and_counts_drops(self):
        store = Store(self.dir / 'queue.sqlite3')
        writer = Writer(store, maxsize=3)
        try:
            writer.stall()
            accepted = 0
            for i in range(10):
                if writer.samples(1, float(i), [('GPU-a', 'b', 'n', 5, 100, 6144, 30, 9)], 5.0):
                    accepted += 1
            self.assertEqual(accepted + writer.drops.get('NVIDIA', 0), 10)
            self.assertGreaterEqual(writer.drops.get('NVIDIA', 0), 6)
            self.assertLessEqual(accepted, 4)
            writer.resume()
        finally:
            writer.close(5.0)

    def test_marker_survives_a_saturated_sample_queue(self):
        path = self.dir / 'marker.sqlite3'
        store = Store(path)
        writer = Writer(store, maxsize=2)
        try:
            sid = store.start('markers', time.time(), 2)
            writer.stall()
            for i in range(50):
                writer.samples(sid, float(i), [('GPU-a', 'b', 'n', 5, 100, 6144, 30, 9)], 5.0)
            self.assertGreater(writer.drops.get('NVIDIA', 0), 0)
            self.assertTrue(writer.event(sid, 12.0, 'Session', 'marker', 'user marker', None, None))
            writer.resume()
        finally:
            writer.finish(sid, 50.0, writer.drops)
            writer.close(10.0)
        check = Store(path)
        try:
            texts = [e['text'] for e in check.events(sid)]
            self.assertIn('user marker', texts)
        finally:
            check.close()

    def test_coverage_ledger_keeps_a_gap_and_extends_a_run(self):
        path = self.dir / 'cover.sqlite3'
        store = Store(path)
        try:
            sid = store.start('coverage', time.time(), 1)
            for t in (0.0, 1.0, 2.0):
                store.write_readings(sid, t, [('GPU-a', 'b', 'n', 5, 100, 6144, 30, 9)], gap=1.5)
            store.write_readings(sid, 30.0, [('GPU-a', 'b', 'n', 5, 100, 6144, 30, 9)], gap=1.5)
            rows = store.coverage(sid)
            self.assertEqual(len(rows), 2)
            self.assertEqual((rows[0]['lo'], rows[0]['hi'], rows[0]['samples']), (0.0, 2.0, 3))
            self.assertEqual((rows[1]['lo'], rows[1]['hi'], rows[1]['samples']), (30.0, 30.0, 1))
        finally:
            store.close()

    def test_capture_status_separates_healthy_partial_and_empty(self):
        path = self.dir / 'status.sqlite3'
        store = Store(path)
        try:
            healthy = store.start('healthy', time.time(), 2)
            store.note_source(healthy, 'NVIDIA', 'ok')
            store.write_readings(healthy, 0.0, [('GPU-a', 'b', 'n', 5, 100, 6144, 30, 9)])
            store.finish(healthy, 1.0)
            self.assertEqual(capture_status(store, healthy), 0)

            partial = store.start('partial', time.time(), 2)
            store.note_source(partial, 'NVIDIA', 'ok')
            store.note_source(partial, 'Ollama', 'error', 'refused')
            store.write_readings(partial, 0.0, [('GPU-a', 'b', 'n', 5, 100, 6144, 30, 9)])
            store.finish(partial, 1.0)
            self.assertEqual(capture_status(store, partial), 4)

            empty = store.start('empty', time.time(), 2)
            store.finish(empty, 1.0)
            self.assertEqual(capture_status(store, empty), 5)
        finally:
            store.close()

    def test_slow_provider_does_not_stall_gpu_recording(self):
        import socket
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        held = []

        def hold():
            try:
                conn, _ = listener.accept()
                held.append(conn)
                time.sleep(20)
            except OSError:
                pass
        threading.Thread(target=hold, daemon=True).start()
        path = self.dir / 'slow.sqlite3'
        origin = 'http://127.0.0.1:%d' % listener.getsockname()[1]
        rec = Recorder(path, 'slow provider', Setup(0.5, (('Temu Borg', origin),)),
                       lambda: ([('GPU-a', 'b', 'n', 5, 100, 6144, 30, 9)], None))
        try:
            time.sleep(2.0)
            rec.stop()
            self.assertTrue(rec.done.wait(12))
            store = Store(path)
            try:
                self.assertGreaterEqual(len(store.readings(rec.sid)), 2)
                states = {row['source']: row for row in store.source_states(rec.sid)}
                # A finished capture reports 'stopped' for a source that ended cleanly.
                self.assertEqual(states['NVIDIA']['state'], 'stopped')
                self.assertEqual(states['NVIDIA']['samples'], len(store.readings(rec.sid)))
                self.assertIn(states['Temu Borg']['state'], ('error', 'stopped'))
                self.assertTrue(store.coverage(rec.sid))
                self.assertIsNotNone(store.session(rec.sid)['end'])
                self.assertEqual(rec.error, None)
            finally:
                store.close()
        finally:
            listener.close()
            for conn in held:
                conn.close()

    def test_installers_ship_every_module_the_app_imports(self):
        root = Path(__file__).resolve().parents[1]
        modules = sorted(p.name for p in root.glob('*.py'))
        self.assertIn('ingest.py', modules)
        install = (root / 'install.sh').read_text()
        deb = (root / 'build-deb.sh').read_text()
        for name in modules:
            self.assertIn(name, install, 'install.sh does not copy ' + name)
            self.assertIn(name, deb, 'build-deb.sh does not package ' + name)

    def test_window_rows_carry_device_labels_when_devices_table_is_empty(self):
        path = self.dir / 'labels.sqlite3'
        store = Store(path)
        try:
            sid = store.start('labels', time.time(), 2)
            store.db.execute('INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?)',
                             (sid, 1.0, 'GPU-a', '00000000:01:00.0', 'RTX 3050', 5, 100, 6144, 30, 9))
            store.db.commit()
            self.assertEqual(store.devices(sid), [])
            rows, truncated = store.window(sid, 0, 10)
            self.assertFalse(truncated)
            self.assertEqual((rows[0]['bus'], rows[0]['name']), ('00000000:01:00.0', 'RTX 3050'))
        finally:
            store.close()

    def test_window_cache_is_bounded_and_clearable(self):
        cache = WindowCache(size=2)
        cache.put('a', 1)
        cache.put('b', 2)
        self.assertEqual(cache.get('a'), 1)
        cache.put('c', 3)
        self.assertIsNone(cache.get('b'))
        self.assertEqual(len(cache), 2)
        cache.clear()
        self.assertEqual(len(cache), 0)

    def test_events_near_returns_the_closest_events_only(self):
        path = self.dir / 'near.sqlite3'
        store = Store(path)
        try:
            sid = store.start('near', time.time(), 2)
            for t in (1.0, 5.0, 100.0):
                store.event(sid, t, 'Session', 'marker', 'marker %s' % t)
            near = store.events_near(sid, 6.0, half=10, limit=2)
            self.assertEqual([e['t'] for e in near], [5.0, 1.0])
            self.assertEqual(store.events_near(sid, 400.0, half=10, limit=2), [])
        finally:
            store.close()


if __name__=='__main__':
    unittest.main()
