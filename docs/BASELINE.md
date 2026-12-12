# Baseline gate — Fleet Replay 0.1.0

Read-only record taken before any change. Date: 12 December 2026.

## What was inspected

| Item | Value |
| --- | --- |
| Repository | `github.com/tbwcheatwood-hue/fleet-replay` |
| Reviewed SHA in the build prompt | `a45570e3e7f0dd5f53ab8c229b97242c18a2179c` |
| HEAD of the clone in this workspace | `a45570e3e7f0dd5f53ab8c229b97242c18a2179c` |
| Drift from the reviewed commit | none — the findings were rechecked against this exact tree |
| Tree size | 1,422 lines: `fleet_replay.py` 540, `replay_core.py` 481, tests 223, shell 90, README 88 |
| Host | Linux workstation, GNOME on Wayland (`XDG_SESSION_TYPE=wayland`) |
| Python | 3.14.4 (system `/usr/bin/python3`) |
| SQLite | 3.46.1 |
| Tk | 8.6 |
| GPUs | 2 × NVIDIA GeForce RTX 3050, 6,144 MiB each, driver 595.112.07, PCI `01:00.0` and `05:00.0` |

## Commands and results

```bash
git clone https://github.com/tbwcheatwood-hue/fleet-replay.git fleet-replay
git rev-parse HEAD                       # a45570e3e7f0dd5f53ab8c229b97242c18a2179c
python3 -m pytest tests -q               # 6 passed in 0.53s
./run.sh --version                       # 0.1.0
./run.sh --db <temp>/demo.sqlite3 --demo-only
python3 tools/bench_baseline.py --runs 9
./run.sh --db <temp>/gpu.sqlite3 --record 7 --interval 2
```

The six repository tests pass on this machine. This is a test result, not a
hardware or gateway benchmark.

### Portable launcher

`./run.sh` finds `/usr/bin/python3` and starts `fleet_replay.py`. `--version`,
`--demo-only` and `--record` all exit 0. The synthetic capture writes 242 sample
rows and 11 events, and its tables are `sessions`, `samples`, `events` — there is
no schema or migration table. The command-line record path writes a session row,
samples, a `stop` event and an `end` timestamp.

The desktop window was opened on the bundled example: it maps at 1100×745, loads
the example capture, and exits 0. **No new screenshot could be taken:**
`ffmpeg` x11grab and Pillow `ImageGrab` both return a black or failing grab
because the session is Wayland, GNOME refuses `ScreenshotWindow` to
unprivileged clients, and no headless X server (`Xvfb`) is installed. The
picture available then was the shipped `docs/preview.png`; it was viewed and
matched the code, but it was not taken here. Repeatable native capture needs a
runner with `Xvfb` plus `tests/smoke_gui.py` and `FLEET_REPLAY_SMOKE_PNG`.

A later pass found a working path: the desktop portal allows one screenshot,
and `tools/capture_window.py` crops it to the app window and deletes the
full-screen file. `docs/screenshot-example.png` and
`docs/screenshot-eight-hours.png` were taken that way on this machine.

### Timing baseline (synthetic fixture, warm cache)

`tools/bench_baseline.py` builds one eight-hour capture in a temporary database:
2 GPUs at a 2 s cadence, plus 10,000 synthetic events. Nine runs each, medians in
milliseconds.

| Query | Rows | Median | p95 |
| --- | --- | --- | --- |
| Whole-session samples, as `update_data` asks for them | 28,802 | 18.49 | 21.08 |
| GUI `update_data` (whole fetch + per-GPU index rebuild) | — | 25.59 | 27.96 |
| 30-second sample window | 32 | 0.020 | 0.067 |
| Whole-session events | 10,250 | 5.79 | 6.34 |
| 30-second event window | 12 | 0.009 | 0.043 |
| Inspector "five nearest" (sorts all events) | — | 0.776 | 0.798 |

The reviewed prompt reported 49.03 ms for the whole-session query and 0.04 ms for
the 30-second query. This machine measured 18.49 ms and 0.020 ms for the same
shape of work, with 28,802 rows instead of 28,800 because the generator includes
both end points. The difference is machine and Python version, not a change in
the code. **The finding stands:** the window query is already about 900 times
cheaper than the whole-session query, both window queries already use an index
(`samples` primary key, `events_time`), and the application does not use them
during a recording refresh.

These are query and materialisation timings. They are not frame times and they
were not measured on the reference workstation.

### Real GPU read (read-only, no service touched)

A 7-second headless capture on the two RTX 3050s produced 8 sample rows, two per
poll, with distinct UUIDs and PCI addresses, all fields readable — no `N/A`:

```
GPU-7a03…3a428  01:00.0  util 0 %    4802 / 6144 MiB  36 °C   9.7 W
GPU-216d…9da45  05:00.0  util 98 %   4497 / 6144 MiB  33 °C  14.6 W
```

Both cards report the same name and the same capacity, so this is the "two
same-name cards" case the prompt names. `nvidia-smi` was already on the machine;
no driver, service or model server was started or changed, and the capture went
to a temporary database.

### Existing user data

`~/.local/share/fleet-replay/sessions.sqlite3` already exists on this machine
with a capture from before this session. Its SHA-256 was recorded before the
baseline runs and was not changed by them:

```
09635498f209cf78e22e90dd60045eadb64c4b050422c01e35856866f262f609
```

Every test and benchmark above used a temporary database.

## Findings rechecked against `a45570e`

| # | Finding from the prompt | Result | Evidence |
| --- | --- | --- | --- |
| 1 | Live refresh reloads every sample and event, rebuilds per-GPU indexes, every 700 ms | reproduced | `fleet_replay.py:198` (`readings(sid)` and `events(sid)` with no range, then rebuild), `fleet_replay.py:301` (`after(700, self.monitor)`) |
| 2 | Draw clears the canvas; inspector sorts all events for five results | reproduced | `fleet_replay.py:389` (`c.delete('all')`), `fleet_replay.py:475` (two `sorted` passes over every event) |
| 3 | Worker-local DB connections, shared stop state, sequential worker joins, no durable coverage ledger | reproduced | `replay_core.py:268`, `:319`, `:339`, `:364` (one `Store` per worker), `:307` (`for worker in workers: worker.join(21)`, serial, up to 63 s with three sources), schema `:33-49` has no coverage or status table |
| 4 | Temu correlation derives position from wall time, clips small future offsets, saves events with no request/attempt link; reader expects one JSON payload per `data:` line | reproduced, with one correction | `replay_core.py:236` rejects anything later than elapsed + 2 s, `:243` clips to `min(when, elapsed)`, `:238-243` key is `stamp:seq:kind` with no request or attempt ID, `:383` skips every line that does not start with `data:` — so multi-line data, `id:`, `event:` and `Last-Event-ID` are ignored. **Correction:** repeated ring events are already deduplicated by `UNIQUE(session,source,event_key)` at `:45-48`; that part of the prompt is narrower than written |
| 5 | No versioned migration ledger, incident bundle, retention UI or A/B comparison | reproduced | a case-insensitive search for `retention`, `bundle`, `compare`, `migrat`, `schema_version` finds no match in code; the schema is `CREATE TABLE IF NOT EXISTS` only |

Two more defects found in the same read, not in the prompt's list:

- **Stop latency is additive.** `Recorder.stop()` shuts the live SSE socket, then
  `run()` joins up to three workers one after another with a 21 s limit each
  (`replay_core.py:303-308`), and only then writes `end` and `duration`. A
  provider that ignores the socket shutdown delays the saved timestamp by
  minutes, and the GUI shows `STOPPING` with no progress until then.
- **`t` is a floating-point second count, not an integer nanosecond count.** It
  is derived from `time.monotonic()`, which is the right clock, but it carries
  no per-row wall anchor, no receive-versus-provider time split and no quality
  flag (`replay_core.py:318-334`).

## Unverified risks (inference, not reproduced)

- Process-to-card placement is not recorded at all, so any later claim about
  which application used which GPU has no basis in the current schema. Confirmed
  by source, not measured.
- No throttle reason is captured. `power.draw` exists; there is no
  `clocks_throttle_reasons` or performance-limit field, so "throttled" cannot be
  stated today, only "coincided".
- WAL growth under a long capture is unmeasured. WAL is enabled
  (`replay_core.py:84`), the default 1,000-page auto-checkpoint applies, and no
  checkpoint policy or size reporting exists.
- LM Studio and Ollama were not contacted during this baseline. Their real
  responses are unverified; only the fixture server in `tests/test_replay.py`
  exercises those paths.
- Temu Borg was not contacted. The pinned event router contract in the README
  was not re-verified against a running gateway.
- The 8-hour duration limit, the 0.5–30 s interval limits and the 8-hour stop are
  code facts; no 8-hour capture was run.

## After Phase A — schema ledger and viewport seam

Phase A added a versioned schema and a bounded viewport query seam. Nothing in
this section was measured before the change; the "before" column is the v0.1
path measured above.

### Schema

- `replay_core.SCHEMA_VERSION` is now `2`, stored in a `meta` table
  (`key`, `value`). Version 0 is a v0.1 database: it has rows but no ledger.
- Migration `0 → 1` adds only the ledger. Migration `1 → 2` adds the `devices`
  table (`session`, `gpu`, `bus`, `name`) and backfills it from the samples that
  v0.1 already recorded. No capture row is rewritten and no value is invented.
- Before any migration of a database that holds captures, the store copies it
  with the SQLite backup API to `sessions.sqlite3.bak-v<from>-<UTC>`, mode 600.
  A database from a newer app is refused with `SchemaTooNew` and exit code 3;
  its file is left alone.

### Seam

- `Store.window()` returns at most the rows the caller can draw and reports
  `truncated` instead of quietly returning the session.
- `Store.envelope()` returns one min/max/count row per bucket per card for a wide
  range, so a spike and a gap both stay visible.
- `Store.events_near()` returns the few closest events with two bounded range
  reads instead of sorting every event.
- `Store.devices()`, `Store.last_sample()` and `WindowCache` (bounded, keyed by
  session, revision and range) complete the seam.
- The desktop app loads one viewport per redraw, sized to about one row per pixel
  per card, and refreshes its session list from a single newest-sample probe.

### Measured (nine runs each, same eight-hour fixture)

| Work | Before (v0.1 path) | After (Phase A) | Rows into Python |
| --- | --- | --- | --- |
| One recording refresh | 26.06 ms median, 29.79 p95 | 0.025 ms median, 0.11 p95 at 30 s zoom | 28,802 → 32 |
| Whole-session redraw at 900 px | 19.06 ms fetch + 26.06 ms rebuild | 15.17 ms median, 16.66 p95 | 28,802 → 1,800 |
| Inspector, five nearest events | 5.90 ms fetch + 0.77 ms sort | 0.011 ms median | 10,250 → 10 |
| Newest sample probe | full session fetch | 0.001 ms median | — |
| Device identity for lanes | from sample rows | 0.002 ms median | — |

Both window queries still use an index
(`sqlite_autoindex_samples_1` and `events_time`).

**Limit at that point:** the whole-session envelope still made SQLite read the
session rows to compute the buckets — 15.17 ms for eight hours. The rollup table
below removes that scan.

### Rollup table (schema 3)

- `rollups` holds one row per 10 seconds per card: count, first and last time,
  and min/max for utilization, VRAM, temperature and power. `rollup_cover`
  records the time span the table covers for each capture.
- The writer refreshes only the bucket it touched, recomputed from that bucket's
  own samples, so a rollup never drifts from the raw data.
- A wide view uses the rollups when the requested bucket is 10 seconds or wider
  and a coverage row exists. A narrower view, or one with no rollup coverage,
  reads the raw samples. The desktop app states which one it used.
- Migration 2 → 3 backfills every existing capture once.

| Work | Before rollup | After rollup |
| --- | --- | --- |
| Wide view of eight hours, 900 px | 12.04 ms median, 12.37 p95 | 3.64 ms median, 4.02 p95 |
| Rows read for that view | 28,802 samples | 5,762 rollup rows |
| Whole-session redraw in the app | 15.17 ms median | 7.24 ms median, 8.74 p95 |
| Rows into Python | 28,802 | 1,800 |

Cost: 5,762 rollup rows for eight hours, which grew this fixture from 4.68 MiB
to 5.19 MiB (11 %). A full backfill of eight hours took 19.4 ms once.

The real window shows `coarse view: 43.2s buckets from 10 s rollups`, 35 canvas
items, on an eight-hour synthetic capture.

`python3 -m pytest tests -q` → **15 passed**.

### Verified

- `python3 -m pytest tests -q` → **12 passed** (6 original + 6 new).
- `python3 tests/smoke_gui.py` → loaded example, scrubbed, inspected an event,
  replayed, recorded, stopped and reopened.
- A real eight-hour synthetic capture opened in the desktop app shows the coarse
  label, 35 canvas items and the clock `00:00.0 / 08:00:00.0`. Checked with a
  one-off script, not a committed test.
- `./run.sh --version`, `--demo-only` and a real 5-second two-GPU `--record` all
  exit 0 and write schema 2 with both device rows.
- A copy of the installed capture database opened as schema 2 without error. It
  holds no sessions, so no backup was made, which is correct.

### Bounded writer, source state and coverage ledger (schema 4)

Before this step each collector opened its own SQLite connection and committed
its own rows, and a provider that raised ended the whole capture.

Now:

- One `ingest.Writer` thread owns the connection and applies jobs in batches
  inside one transaction. Collectors only queue work.
- The queue is bounded (4,000 jobs). A full queue drops the newest sample and
  counts the drop per source. Markers, errors and source-state changes use a
  separate 512-slot lane that the writer always drains first, so a saturated
  sample lane cannot lose a user marker. Both have tests.
- `sources` holds one row per capture per provider: state, detail, last success,
  last attempt, drops, sample and event counts. `coverage` holds one row per
  uninterrupted window per provider, so a gap is a missing row, not a zero.
- A collector exception is recorded against that source. The GPU lane keeps
  recording.
- Headless captures return 0 healthy, 4 partial, 5 nothing measured, 1 failure,
  3 schema too new, and print one line per source.

| Work | Before | After |
| --- | --- | --- |
| 2,000 events written | 21.5 ms (one commit per event) | 13.3 ms (batched, finalised) |
| Producer time with the writer stalled | blocked until the write returned | 3.0 ms for 5,000 puts, 4,500 dropped and counted |

Checked end to end on this machine: a 4 s GPU-only capture returns 0; the same
capture with a dead provider returns 4 and shows `Temu Borg error (Inference
stream unavailable; reconnecting.)`; both write schema 4 with `sources` and
`coverage` rows. `python3 -m pytest tests -q` → **21 passed**.

### Stop and install

- All collectors now share one 6 s stop deadline instead of 21 s each in turn.
  A collector that misses the deadline is named in a `stop_partial` event, and
  the capture is still finalised. A test stops a capture whose provider never
  answers and gets a saved capture in under 10 s.
- The local per-user install was upgraded from the 0.1.0 copy to the 0.2.0 build:
  `/usr/bin/install.sh` placed both source files, the menu entry and the desktop
  shortcut. The installed copy matches the repository file by file, reports
  `0.2.0`, and writes a schema 3 capture with 26 rollup rows on a temporary
  database. The user capture file was not opened and its checksum did not change.

## What this gate does not claim

No live GPU gateway benchmark, no frame-time measurement, no packaging test and
no accessibility test was done. Nothing was installed, published, deployed or
enabled on the network. Only the synthetic fixture and one read-only
`nvidia-smi` capture produced the numbers above.
