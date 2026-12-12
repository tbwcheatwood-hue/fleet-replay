#!/bin/sh
# Installs for the current account. No sudo, services, or changes to other apps.
set -eu
src="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
bin="$HOME/.local/bin"
data=${XDG_DATA_HOME:-"$HOME/.local/share"}
app="$data/fleet-replay/app"
launcher="$data/applications/fleet-replay.desktop"
desktop="$(xdg-user-dir DESKTOP 2>/dev/null || true)"
if [ -z "$desktop" ] || [ "$desktop" = "$HOME" ]; then desktop="$HOME/Desktop"; fi
shortcut="$desktop/Fleet-Replay.desktop"
case "${1:-}" in
  '') ;;
  --uninstall)
    rm -f -- "$bin/fleet-replay" "$app/fleet_replay.py" "$app/replay_core.py" "$app/ingest.py" "$app/run.sh" "$app/fleet-replay.svg" "$launcher" "$shortcut"
    printf '%s\n' 'Launchers removed. Your replay database was kept.'
    exit 0;;
  *) printf '%s\n' 'Usage: ./install.sh [--uninstall]' >&2; exit 2;;
esac
/usr/bin/python3 -c 'import tkinter' 2>/dev/null || {
  printf '%s\n' 'Install Python Tk first (Ubuntu/Debian: sudo apt install python3-tk).' >&2
  exit 1
}
mkdir -p -- "$bin" "$app" "$(dirname -- "$launcher")" "$desktop"
install -m 644 -- "$src/fleet_replay.py" "$src/replay_core.py" "$src/ingest.py" "$src/fleet-replay.svg" "$app"
install -m 755 -- "$src/run.sh" "$app/run.sh"
/usr/bin/python3 - "$bin/fleet-replay" "$app/run.sh" "$launcher" "$shortcut" "$app/fleet-replay.svg" <<'PYI'
from pathlib import Path
import shlex
import sys
command, run, launcher, shortcut, icon = map(Path,sys.argv[1:])
def esc_exec(value):
    # Desktop Entry Exec quoted-argument escaping and field-code escaping.
    value = str(value).replace('%','%%')
    return '"'+''.join(('\\\\'+c if c in '\\`$\"' else c) for c in value)+'"'
def write(path, text, mode):
    t = path.with_name('.'+path.name+'.fleet-tmp')
    t.write_text(text,encoding='utf-8')
    t.chmod(mode)
    t.replace(path)
write(command,'#!/bin/sh\nexec '+shlex.quote(str(run))+' "$@"\n',0o755)
entry='[Desktop Entry]\nType=Application\nName=Fleet Replay\nComment=Replay GPU and inference activity\nExec='+esc_exec(command)+'\nIcon='+str(icon).replace('\\','\\\\')+'\nTerminal=false\nCategories=System;Monitor;\n'
write(launcher,entry,0o644)
write(shortcut,entry,0o755)
PYI
if command -v gio >/dev/null 2>&1; then gio set "$shortcut" metadata::trusted true 2>/dev/null || true; fi
printf 'Installed Fleet Replay. Desktop shortcut: %s\n' "$shortcut"
printf 'Try the sample: %s --example\n' "$bin/fleet-replay"
