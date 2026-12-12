#!/usr/bin/env python3
"""Reproduce the v0.1.0 baseline numbers on a synthetic fixture.

Builds an eight-hour, two-GPU capture (2 s cadence = 28,800 sample rows) plus
10,000 synthetic events in a temporary database, then times:

  * whole-session sample materialisation, as `update_data` does it
  * the same plus the per-GPU index rebuild `update_data` performs
  * a 30-second sample window, as a drag would ask for
  * whole-session and 30-second event queries, as `render_details` does them
  * sorting every event to pick the five nearest the playhead

These are query and materialisation timings. They are not frame times, and they
say nothing about a real workstation. Warm cache is the default; pass --cold to
drop the page cache between passes (needs root) is NOT done here: this script
only reports warm numbers and says so.

Usage: python3 tools/bench_baseline.py [--runs 9] [--events 10000]
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ingest import Writer  # noqa: E402
from replay_core import Store, add_demo  # noqa: E402

INGEST_RECORDS = 2000

GPU_ROWS = 2
CADENCE = 2.0
HOURS = 8


def percentile(values, pct):
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, int(round((len(ordered) - 1) * pct))))
    return ordered[k]


def timed(fn, runs):
    out, fetched = [], 0
    for _ in range(runs):
        start = time.perf_counter()
        result = fn()
        out.append((time.perf_counter() - start) * 1000)
        fetched = len(result) if hasattr(result, '__len__') else fetched
    return out, fetched


def build(store, hours, events):
    span = int(hours * 3600)
    sid = store.start('BENCH synthetic eight-hour capture', time.time(), CADENCE, True, ('LM Studio', 'Temu Borg'))
    buses = ('00000000:01:00.0', '00000000:05:00.0')
    rows = []
    for i in range(0, span + 1, int(CADENCE)):
        for g in range(GPU_ROWS):
            wave = 70 + 20 * ((i / 600 + g) % 2)
            rows.append((sid, float(i), 'GPU-bench%d' % g, buses[g], 'RTX 3050',
                         wave, 1200 + 900 * g, 6144, 42 + g * 3, 25 + g * 10))
    store.db.executemany('INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?)', rows)
    store.db.executemany('INSERT OR IGNORE INTO devices(session,gpu,bus,name) VALUES (?,?,?,?)',
                         [(sid, 'GPU-bench%d' % g, buses[g], 'RTX 3050') for g in range(GPU_ROWS)])
    store.db.commit()
    ev = []
    for n in range(events):
        t = span * n / max(events, 1)
        kind = ('inference_dispatch', 'inference_complete', 'inference_error')[n % 3]
        ev.append((sid, t, 'Temu Borg', kind, 'Request %s · bench-model' % kind, 1200 + n % 900,
                   'bench:%d:%s' % (n, kind)))
    for n in range(0, events, 40):
        ev.append((sid, float(span * n / max(events, 1)), 'Session', 'marker', 'bench marker', None, 'mk:%d' % n))
    store.db.executemany('INSERT OR IGNORE INTO events(session,t,source,kind,text,latency,event_key) '
                         'VALUES (?,?,?,?,?,?,?)', ev)
    store.db.commit()
    store.finish(sid, span)
    started = time.perf_counter()
    rollup_rows = store.rebuild_rollups(sid)
    build_rollups = (time.perf_counter() - started) * 1000
    sample_count = store.db.execute('SELECT count(*) FROM samples WHERE session=?', (sid,)).fetchone()[0]
    event_count = store.db.execute('SELECT count(*) FROM events WHERE session=?', (sid,)).fetchone()[0]
    return sid, span, sample_count, event_count, rollup_rows, build_rollups


def gui_update_data(store, sid):
    """What FleetApp.update_data does today: full fetch plus index rebuild."""
    samples = store.readings(sid)
    ev = store.events(sid)
    rows, times, pci = {}, {}, {}
    from collections import defaultdict
    bucket = defaultdict(list)
    for r in samples:
        bucket[r['gpu']].append(r)
    rows = dict(sorted(bucket.items(), key=lambda v: (v[1][0]['bus'], v[0])))
    for gpu, rr in rows.items():
        times[gpu] = [r['t'] for r in rr]
        pci[gpu] = rr[0]['bus']
    return samples, ev, rows, times, pci


def gui_refresh_new(store, sid, left, right, pixels):
    """The Phase A path: one window bounded by pixels, one envelope if it is too big."""
    rows, truncated = store.window(sid, left, right, limit=max(64, int(pixels) * 2))
    if truncated:
        rows = store.envelope(sid, left, right, max((right - left) / max(pixels, 2), 1.0))
    store.events_window(sid, left, right)
    return rows


def ingest_old_path(store, sid, n=INGEST_RECORDS):
    """What a 0.2.0 collector did: one committed statement per event on its own loop."""
    for i in range(n):
        store.event(sid, float(i), 'Temu Borg', 'inference_complete', 'bench event', 10, 'old:%d' % i)


def ingest_writer_path(path, sid, n=INGEST_RECORDS):
    """The Phase A path: bounded queue, batched commits, one writer."""
    writer = Writer(Store(path))
    for i in range(n):
        writer.event(sid, float(i), 'Temu Borg', 'inference_complete', 'bench event', 10, 'new:%d' % i)
    writer.finish(sid, float(n), writer.drops)
    ok = writer.close(20.0)
    check = Store(path)
    try:
        rows = check.db.execute('SELECT count(*) FROM events WHERE session=?', (sid,)).fetchone()[0]
    finally:
        check.close()
    return ok, rows


def producer_while_stalled(path, maxsize=500, n=5000):
    """How long a collector waits when the writer is stuck, and what it drops."""
    writer = Writer(Store(path), maxsize=maxsize)
    writer.stall()
    started = time.perf_counter()
    for i in range(n):
        writer.samples(1, float(i), [('GPU-a', 'b', 'n', 5, 100, 6144, 30, 9)], 5.0)
    elapsed = (time.perf_counter() - started) * 1000
    drops = writer.drops.get('NVIDIA', 0)
    writer.resume()
    writer.close(20.0)
    return elapsed, drops


def inspector_nearest(ev, cursor):
    """What render_details does today: sort every event, keep five."""
    return sorted(sorted(ev, key=lambda e: (abs(e['t'] - cursor), e['t']))[:5], key=lambda e: e['t'])


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--runs', type=int, default=9)
    ap.add_argument('--hours', type=float, default=HOURS)
    ap.add_argument('--events', type=int, default=10000)
    ap.add_argument('--json', action='store_true', help='machine-readable output')
    args = ap.parse_args(argv)

    report = {'python': sys.version.split()[0], 'sqlite': sqlite3.sqlite_version,
              'hours': args.hours, 'cadence_s': CADENCE, 'gpus': GPU_ROWS, 'runs': args.runs}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'bench.sqlite3'
        store = Store(path)
        try:
            started = time.perf_counter()
            sid, span, samples, events, rollup_rows, rollup_ms = build(store, args.hours, args.events)
            report['fixture_build_s'] = round(time.perf_counter() - started, 2)
            report['rollup_rows'] = rollup_rows
            report['rollup_build_ms'] = round(rollup_ms, 2)
            report['sample_rows'] = samples
            report['event_rows'] = events
            report['duration_s'] = span
            report['db_bytes'] = path.stat().st_size
            left = span / 2
            right = left + 30

            t, n = timed(lambda: store.readings(sid), args.runs)
            report['whole_session_samples_ms'] = {'runs': args.runs, 'median': round(statistics.median(t), 3),
                                                  'min': round(min(t), 3), 'p95': round(percentile(t, .95), 3),
                                                  'rows': n}
            t2, n2 = timed(lambda: store.readings(sid, left, right), args.runs)
            report['window_30s_samples_ms'] = {'runs': args.runs, 'median': round(statistics.median(t2), 3),
                                               'min': round(min(t2), 3), 'p95': round(percentile(t2, .95), 3),
                                               'rows': n2}
            t3, n3 = timed(lambda: store.events(sid), args.runs)
            report['whole_session_events_ms'] = {'runs': args.runs, 'median': round(statistics.median(t3), 3),
                                                 'p95': round(percentile(t3, .95), 3), 'rows': n3}
            t4, n4 = timed(lambda: store.events(sid, left, right), args.runs)
            report['window_30s_events_ms'] = {'runs': args.runs, 'median': round(statistics.median(t4), 3),
                                              'p95': round(percentile(t4, .95), 3), 'rows': n4}
            t5, _ = timed(lambda: gui_update_data(store, sid), args.runs)
            report['gui_update_data_ms'] = {'runs': args.runs, 'median': round(statistics.median(t5), 3),
                                            'p95': round(percentile(t5, .95), 3)}
            ev = store.events(sid)
            t6, _ = timed(lambda: inspector_nearest(ev, left), args.runs)
            report['inspector_sort_all_events_ms'] = {'runs': args.runs,
                                                      'median': round(statistics.median(t6), 3),
                                                      'p95': round(percentile(t6, .95), 3)}
            t6b, _ = timed(lambda: store.envelope(sid, 0, span, 32, source='samples'), args.runs)
            report['envelope_whole_session_samples_ms'] = {'runs': args.runs,
                                                           'median': round(statistics.median(t6b), 3),
                                                           'p95': round(percentile(t6b, .95), 3)}
            t6c, n6c = timed(lambda: store.envelope(sid, 0, span, 32), args.runs)
            report['envelope_whole_session_rollups_ms'] = {'runs': args.runs,
                                                           'median': round(statistics.median(t6c), 3),
                                                           'p95': round(percentile(t6c, .95), 3),
                                                           'rows': n6c,
                                                           'source': store.last_envelope_source}
            ingest_sid = store.start('BENCH ingest old path', time.time(), CADENCE, True, ('Temu Borg',))
            started = time.perf_counter()
            ingest_old_path(store, ingest_sid)
            report['ingest_old_ms'] = round((time.perf_counter() - started) * 1000, 1)
            store.finish(ingest_sid, float(INGEST_RECORDS))
            writer_sid = store.start('BENCH ingest writer path', time.time(), CADENCE, True, ('Temu Borg',))
            started = time.perf_counter()
            report['ingest_writer_ok'], report['ingest_writer_rows'] = ingest_writer_path(store.path, writer_sid)
            report['ingest_writer_ms'] = round((time.perf_counter() - started) * 1000, 1)
            stalled_ms, stalled_drops = producer_while_stalled(store.path)
            report['producer_stalled_ms'] = round(stalled_ms, 1)
            report['producer_stalled_drops'] = stalled_drops
            report['ingest_records'] = INGEST_RECORDS
            t7, n7 = timed(lambda: gui_refresh_new(store, sid, left, right, 900), args.runs)
            report['seam_30s_refresh_ms'] = {'runs': args.runs, 'median': round(statistics.median(t7), 3),
                                             'p95': round(percentile(t7, .95), 3), 'rows': n7}
            t8, n8 = timed(lambda: gui_refresh_new(store, sid, 0, span, 900), args.runs)
            report['seam_whole_session_refresh_ms'] = {'runs': args.runs, 'median': round(statistics.median(t8), 3),
                                                       'p95': round(percentile(t8, .95), 3)}
            t9, _ = timed(lambda: store.last_sample(sid), args.runs)
            report['last_sample_ms'] = {'runs': args.runs, 'median': round(statistics.median(t9), 3),
                                        'p95': round(percentile(t9, .95), 3)}
            t10, n10 = timed(lambda: store.events_near(sid, left), args.runs)
            report['events_near_ms'] = {'runs': args.runs, 'median': round(statistics.median(t10), 3),
                                        'p95': round(percentile(t10, .95), 3), 'rows': n10}
            t11, n11 = timed(lambda: store.devices(sid), args.runs)
            report['devices_ms'] = {'runs': args.runs, 'median': round(statistics.median(t11), 3),
                                    'p95': round(percentile(t11, .95), 3), 'rows': n11}
            big, truncated = store.window(sid, 0, span, limit=max(64, 900 * 2))
            report['whole_session_window'] = {'rows_returned': len(big), 'truncated': truncated,
                                              'rows_in_session': samples}
            plan = store.db.execute('EXPLAIN QUERY PLAN SELECT * FROM samples WHERE session=? AND t BETWEEN ? AND ? '
                                    'ORDER BY t,gpu', (sid, left, right)).fetchall()
            report['window_plan'] = [tuple(r) for r in plan]
            plan_ev = store.db.execute('EXPLAIN QUERY PLAN SELECT * FROM events WHERE session=? AND t BETWEEN ? AND ? '
                                       'ORDER BY t,id', (sid, left, right)).fetchall()
            report['window_event_plan'] = [tuple(r) for r in plan_ev]
        finally:
            store.close()
        report['db_bytes_final'] = os.path.getsize(path)

    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    print('Fleet Replay baseline benchmark — synthetic fixture, warm cache, not a GPU measurement')
    print('  python %s · sqlite %s · fixture built in %ss · %s sample rows · %s event rows'
          % (report['python'], report['sqlite'], report['fixture_build_s'],
             report['sample_rows'], report['event_rows']))
    for key, label in [('whole_session_samples_ms', 'whole session samples'),
                       ('window_30s_samples_ms', '30 s window samples'),
                       ('whole_session_events_ms', 'whole session events'),
                       ('window_30s_events_ms', '30 s window events'),
                       ('gui_update_data_ms', 'GUI update_data (fetch + index rebuild)'),
                       ('inspector_sort_all_events_ms', 'inspector pick-5 (sort all events)'),
                       ('envelope_whole_session_samples_ms', 'Phase A: wide view from samples'),
                       ('envelope_whole_session_rollups_ms', 'Phase A: wide view from 10 s rollups'),
                       ('seam_30s_refresh_ms', 'Phase A: 30 s redraw (bounded window)'),
                       ('seam_whole_session_refresh_ms', 'Phase A: whole-session redraw (envelope)'),
                       ('last_sample_ms', 'Phase A: newest sample probe'),
                       ('events_near_ms', 'Phase A: five nearest events'),
                       ('devices_ms', 'Phase A: device identity list')]:
        d = report[key]
        print('  %-38s median %8.3f ms   p95 %8.3f ms   rows %s'
              % (label, d['median'], d['p95'], d.get('rows', '-')))
    print('  ingest %d events, old one-commit-per-event path: %s ms' % (report['ingest_records'], report['ingest_old_ms']))
    print('  ingest %d events, bounded writer (finalised=%s, rows=%s): %s ms'
          % (report['ingest_records'], report['ingest_writer_ok'], report['ingest_writer_rows'],
             report['ingest_writer_ms']))
    print('  producer time with the writer stalled (5000 puts): %s ms, dropped %s'
          % (report['producer_stalled_ms'], report['producer_stalled_drops']))
    print('  whole-session window at a 900 px width:', report['whole_session_window'])
    print('  window sample plan:', report['window_plan'])
    print('  window event plan: ', report['window_event_plan'])
    return 0


if __name__ == '__main__':
    sys.exit(main())
