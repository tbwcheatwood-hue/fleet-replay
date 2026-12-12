#!/bin/sh
set -eu
base="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
python=${FLEET_REPLAY_PYTHON:-/usr/bin/python3}
if [ ! -x "$python" ]; then python=${FLEET_REPLAY_PYTHON:-python3}; fi
exec "$python" "$base/fleet_replay.py" "$@"
