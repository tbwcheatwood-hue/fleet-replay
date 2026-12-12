# Fleet Replay roadmap — owner, status, definition of done

One line per requirement group from the build prompt. Owner names are the
subagent scopes named in the prompt's appendix; when no subagent runner is
available the lead does the work serially and says so here.

Status words: `not started` · `in progress` · `verified (fixture)` ·
`verified (hardware)` · `blocked` · `deferred by design`.

| # | Requirement | Owner | Status | Definition of done |
| --- | --- | --- | --- | --- |
| §1 | Baseline gate: pin HEAD, recheck findings, tests, benchmark, launch | baseline_auditor | verified (fixture) | `docs/BASELINE.md` records the SHA, commands, numbers and unverified risks |
| §3 | Versioned schema + v0.1 migration ledger | storage_migration | verified (fixture) | done: `meta` ledger, 0→1→2, backup before upgrade, newer schema refused |
| §3 | Bounded ingest, one writer, per-source coverage ledger | capture_runtime | verified (fixture) | one queue + urgent lane, drops counted per source, `sources` and `coverage` tables, CLI status codes 0/4/5 |
| §3 | Explicit stop/pause/recovery states + CLI statuses | capture_runtime | in progress | one shared 6 s stop deadline and a `stop_partial` note are done; pause/resume and distinct CLI statuses still open |
| §3 | Clock, identity and quality flags on every observation | time_and_identity | not started | late, reordered and future-stamped events keep their reported time and a quality flag |
| §7 | Indexed viewport queries, bounded cache | viewport_queries | in progress | window, envelope, nearest-event and cache seam done and measured; keyset paging for the event list still open |
| §7 | Bucket rollup table so a wide view is bounded inside SQLite | storage_migration | verified (fixture) | 10 s rollups, exact per-write refresh, wide view 12.04 ms → 3.64 ms; spikes and gaps preserved |
| §2 | Timeline: minimap, brush, zoom, playback, marker navigation | timeline_replay | not started | input-to-visible p95 < 50 ms on the eight-hour fixture; keyboard and pointer smoke pass |
| §2 | Evidence Inspector with labels (Measured/Reported/Correlated/Unknown) | evidence_ui | not started | cursor and range cards show age, units, coverage and provenance |
| §2 | Capture Library: search, page, pin, tag, archive, safe delete | capture_library | not started | delete preview lists the exact captures; pins are never removed silently |
| §2 | Live workspace: source picker, preflight, honest status | live_workspace | not started | dropped samples and last success are visible; no probe prompt is sent |
| §2 | Compare workspace (A/B, alignment, coverage) | compare_workspace | not started | axes that differ get separate views; resampling is stated, never implied |
| §2 | Accessibility pass (focus, keyboard, scaling, contrast) | accessibility_review | not started | keyboard-only run of record → scrub → export; 100/125/200 % checked |
| §2 | Three synthetic demos + 60 s walkthrough | demo_fixtures | not started | demo, slowdown, compare and export work with no hardware |
| §4 | NVIDIA capability probe per metric, distinct states | gpu_telemetry | not started | unsupported, denied, offline, timeout and invalid are separate states |
| §4 | Host pressure and optional frame-time import | host_and_frames | not started | units and alignment method shown; frame pacing never implied by a 2 s poll |
| §5 | LM Studio and Ollama residency, independently | model_residency | not started | loaded instances counted, poll uncertainty shown, no health prompt sent |
| §5 | Temu Borg SSE envelope, gaps, reconnect, dedup | temu_stream | not started | multi-line data, comments, IDs and restart replays have fixtures |
| §5 | Request waterfall with honest pairing | request_correlation | not started | unpaired dispatch/completion stay two points under an uncertainty band |
| §6 | Five deterministic evidence rules | deterministic_evidence | not started | each rule has a fixture with an expected card and a manual next check |
| §6 | Comparison statistics and guided experiment | comparison_analysis | not started | median/P95 with sample counts; small samples suppress high quantiles |
| §7 | Privacy review, redaction, network boundary | privacy_review | in progress (read-only) | data inventory plus redaction checks on every export path |
| §7 | Incident bundle, CSV streaming, safe import | incident_exchange | not started | import rejects path escape, bad checksum and wrong schema |
| §7 | Packaging, launcher, upgrade and uninstall | linux_packaging | not started | install with spaces in the path; uninstall keeps captures; rollback documented |
| §8 | Optional local explanation (LM Studio, Ollama) | local_explainer | not started | unknown evidence IDs rejected; cancellation and offline fallback work |
| §9 | Independent verification of every gate | verification_lead | not started | green only from an integrated build; empty or mocked tests never count |

## Known limits of this checkout

- The reviewed commit is `a45570e3e7f0dd5f53ab8c229b97242c18a2179c`. The clone in
  this workspace is exactly that commit.
- No NVIDIA device, driver report or live inference server was used for the
  baseline. Every number in `docs/BASELINE.md` comes from a synthetic fixture.
