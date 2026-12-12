#!/bin/sh
set -eu
base="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
dst=${1:-"$base/fleet-replay_0.2.0_all.deb"}
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT HUP INT TERM
mkdir -p "$tmp/DEBIAN" "$tmp/usr/bin" "$tmp/usr/lib/fleet-replay" "$tmp/usr/share/applications" "$tmp/usr/share/icons/hicolor/scalable/apps"
cat > "$tmp/DEBIAN/control" <<'CTRL'
Package: fleet-replay
Version: 0.2.0
Section: utils
Priority: optional
Architecture: all
Depends: python3 (>= 3.10), python3-tk
Maintainer: Fleet Replay contributors <fleet-replay@localhost>
Description: Local GPU and inference session recorder
 Record NVIDIA telemetry and optional localhost inference events for replay.
CTRL
install -m 644 "$base/fleet_replay.py" "$base/replay_core.py" "$base/ingest.py" "$tmp/usr/lib/fleet-replay/"
install -m 644 "$base/fleet-replay.svg" "$tmp/usr/share/icons/hicolor/scalable/apps/fleet-replay.svg"
cat > "$tmp/usr/bin/fleet-replay" <<'LAUNCH'
#!/bin/sh
exec /usr/bin/python3 /usr/lib/fleet-replay/fleet_replay.py "$@"
LAUNCH
chmod 755 "$tmp/usr/bin/fleet-replay"
cat > "$tmp/usr/share/applications/fleet-replay.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=Fleet Replay
Comment=Replay GPU and inference activity
Exec=fleet-replay
Icon=fleet-replay
Terminal=false
Categories=System;Monitor;
DESKTOP
dpkg-deb --root-owner-group --build "$tmp" "$dst"
