# Fleet Replay

A standalone Linux desktop recorder and timeline for a two-GPU workstation. Home Fleet Monitor shows what is happening now. Fleet Replay records a window of activity so you can inspect what happened before and after a slowdown.

![Fleet Replay showing two GPU lanes, a Temu Borg request lane and the evidence list](docs/screenshot-example.png)

*Screenshots use the bundled synthetic capture, not real workstation data. The strip under the chart is the minimap; the amber band is a selected range.*

![Fleet Replay drawing an eight-hour capture from 10 s rollup buckets](docs/screenshot-eight-hours.png)

*The second image is an eight-hour synthetic capture drawn from the 10 s
rollup table. The single spike near 05:00 survives the rollup.*

Both images come from `tools/capture_window.py`, which opens the app on a
synthetic capture and keeps only the app window from a desktop screenshot.

## Download and install

On Ubuntu/Debian, ensure `python3` and `python3-tk` are installed. Fleet Replay uses Python 3.10+ and no pip dependencies. Both downloads below are version 0.2.0; `./run.sh --version` prints the same number.

### Desktop shortcut (recommended)

Download [Fleet-Replay-Linux.zip](downloads/Fleet-Replay-Linux.zip?raw=true). From the directory where you saved it:

```bash
unzip Fleet-Replay-Linux.zip
cd Fleet-Replay
./install.sh
```

This is a per-user install. It adds **Fleet Replay** to your application menu, creates **Fleet-Replay.desktop** on your desktop, and makes no changes to system packages. Some desktops ask you to right-click the launcher and select **Allow Launching**. If Tk is missing on Ubuntu/Debian, install it with `sudo apt install python3-tk`, then rerun the script. Run `./install.sh --uninstall` to remove the app and launchers while keeping recordings.

### Ubuntu/Debian package

Download [fleet-replay_0.2.0_all.deb](downloads/fleet-replay_0.2.0_all.deb?raw=true). In the same folder as that file:

```bash
sudo apt install ./fleet-replay_0.2.0_all.deb
fleet-replay --example
```

The .deb installs the app-menu launcher. Use the ZIP route instead if you want the desktop shortcut without a system install. The two installers are alternatives, not prerequisites for each other. [SHA-256 checksums](downloads/SHA256SUMS) are available for both downloads.

### Try it without installing

Extract the ZIP, or clone this repository, then run `./run.sh --example` from the project directory. The **Example** button works without GPUs or a server.

## First real capture: check the two-card split

1. On the workstation, run `nvidia-smi -L` and identify the GPUs by PCI bus address/UUID. Fleet Replay uses NVIDIA's `nvidia-smi` and keeps two similarly named cards separate by UUID. It shows PCI bus IDs as readable labels.
2. Open **Record**, name the capture, and leave the GPU interval at 2 seconds. Enable optional local data sources if desired. Leave them off for a GPU-only recording.
3. Add markers just **before** each phase: graphics only, AI only, and both. Stop the capture, click or drag to a marker, and compare activity across the two GPU rows. Cyan is GPU utilization; violet is VRAM used as a fraction of that card's capacity. Exact readings, temperatures, and power are shown near the cursor when available. Gaps or unavailable sensors are not zeros.
4. Press Space with the chart focused to replay/pause; use the arrow keys to step or double-click an event to jump to it. Choose a shorter zoom window for a close-up, or drag across the strip under the chart to pick any range, such as 30 seconds around a slowdown. Double-click the strip to go back to the whole capture. Export CSV only when you want to share or analyze the capture.

The timing of events can suggest a cause but cannot establish one. Fleet Replay does not assign applications to cards or inspect process names. A model load does not prove that inference is using a specific GPU. Temu Borg elapsed values are durations reported by the gateway, not separate queue/wait measurements.

## Optional local sources

| Source | Default origin | Observed signal |
| --- | --- | --- |
| LM Studio | `http://127.0.0.1:1234` | Native `GET /api/v1/models`; records changes to loaded model names, not the downloaded catalog. |
| Ollama | `http://127.0.0.1:11434` | `GET /api/ps`; records changes to running model names. |
| Temu Borg | `http://127.0.0.1:5173` | `GET /api/swarm/tail`; records inference dispatches, completions, failures, and supplied duration. Change the port if your gateway uses a different one, such as 8080. |

Only explicitly enabled sources are contacted, and only on localhost; no redirects, proxies, discovery scans, or outbound telemetry. For authentication, put the appropriate token in the launch environment, **not a URL or a command argument**: `FLEET_REPLAY_LM_STUDIO_TOKEN` or `FLEET_REPLAY_TEMU_TOKEN`. Use the Temu Borg chat/gateway API key accepted by its event endpoint; no operator key is required when a valid gateway key is supported. For example in Bash:

```bash
read -rsp 'Temu Borg gateway key: ' FLEET_REPLAY_TEMU_TOKEN; echo
export FLEET_REPLAY_TEMU_TOKEN
./run.sh
unset FLEET_REPLAY_TEMU_TOKEN
```

Endpoints use normal HTTPS verification if HTTPS is configured. Tokens are not saved. Fleet Replay discards unrelated event types and never persists prompts, responses, raw events, node identities, gateway trace IDs, or tool output. It stores model names, marker text, telemetry, and timestamps locally. Review exported CSV before sharing. Fleet Replay does not modify, install, or run either inference service.

## Local data and CLI

Recordings are saved under `$XDG_DATA_HOME/fleet-replay/sessions.sqlite3` (default `~/.local/share/fleet-replay/sessions.sqlite3`). A capture database from version 0.1.0 is upgraded in place the first time this version opens it. Before it changes anything it copies the file to `sessions.sqlite3.bak-v0-<UTC time>` with SQLite's backup API, so every old sample stays readable. A database written by a newer version is refused with a message and left untouched. No history is purged automatically. A recording ends after 8 hours at the latest; closing the app stops its capture. An interrupted capture is marked incomplete on restart and existing samples remain readable.

```bash
./run.sh --record 30 --interval 2 --name "Graphics + AI" --lm-studio
./run.sh --record 30 --temu-borg http://127.0.0.1:8080
./run.sh --db /tmp/fleet-demo.sqlite --demo-only
/usr/bin/python3 -m unittest discover -s tests -v
```

A headless capture prints one line per source (state, samples, events, drops) and
returns a status you can branch on:

| Code | Meaning |
| --- | --- |
| 0 | Every selected source ended cleanly and samples were recorded |
| 4 | Partial evidence: a source errored, stalled or dropped data |
| 5 | Nothing was measured: no GPU samples at all |
| 1 | The capture or its database failed |
| 3 | The database was written by a newer Fleet Replay |

Every capture now carries a `sources` row per provider (state, last success,
drops) and a `coverage` row per uninterrupted window. A failed provider never
stops the GPU lane: its state shows the error while the recording continues.

Sources: [NVIDIA SMI](https://docs.nvidia.com/deploy/nvidia-smi/), [LM Studio REST model list](https://lmstudio.ai/docs/developer/rest/list), [Ollama running models](https://docs.ollama.com/api/ps), and the [Temu Borg event router](https://github.com/tbwcheatwood-hue/Temu_Borg/blob/dc2af016d65e697f539cc03d3fc2ee94111585bd/daemon/src/ide/tail.rs). This first release does not include a model-generated diagnosis; the replay and nearby-event panel show the underlying evidence.


## Troubleshooting and verification

- **No GPU samples:** Run `nvidia-smi` on the machine doing the capture. It must see the NVIDIA driver and cards. The built-in example should still open.
- **No model lane events:** Enable the provider in **Record**, check its localhost URL, and confirm the model server is running. An empty loaded-model list is distinct from a connection error.
- **Temu Borg authorization error:** Verify that the gateway accepts that key and was launched at the configured port. Pass the key through the launch environment only.
- **Close the app during a capture:** Fleet Replay asks its collectors to stop and saves the open recording. If the app or OS crashes instead, the next launch can open the incomplete capture.
- **Test coverage:** Unit/integration tests cover NVIDIA parsing, duplicate model names, the optional HTTP/SSE sources, privacy filtering, the schema migrations, the rollup table, the bounded writer and export. The native window is driven by `tests/smoke_gui.py` with a synthetic capture. Live dual-GPU and inference hardware testing is separate.
