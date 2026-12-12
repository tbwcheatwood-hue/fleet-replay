#!/usr/bin/env python3
"""Capture a screenshot of the Fleet Replay window only.

The Wayland desktop refuses a direct X11 grab, so this asks the desktop portal
for one screenshot, crops it to the app window, writes that crop, and deletes
the full-screen file the portal produced. Nothing else on the screen is kept.

Usage:
    python3 tools/capture_window.py OUT.png [--db PATH] [--build-eight-hours]

The example capture is synthetic. The eight-hour option builds a synthetic
capture in a temporary database so the wide-view path can be photographed.
"""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import time
import tkinter as tk
import urllib.parse

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from fleet_replay import main  # noqa: E402
from replay_core import Store  # noqa: E402


def portal_screenshot():
    """One screenshot through org.freedesktop.portal.Screenshot. Returns a path."""
    import gi
    gi.require_version('Gio', '2.0')
    from gi.repository import Gio, GLib

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    token = 'fleetreplay%d' % os.getpid()
    sender = bus.get_unique_name().replace(':', '').replace('.', '_')
    handle = '/org/freedesktop/portal/desktop/request/%s/%s' % (sender, token)
    loop = GLib.MainLoop()
    result = {}

    def on_response(_conn, _sender, _path, _iface, _signal, params):
        code, values = params.unpack()
        result['code'] = code
        result['uri'] = (values or {}).get('uri')
        loop.quit()

    bus.signal_subscribe('org.freedesktop.portal.Desktop', 'org.freedesktop.portal.Request',
                         'Response', handle, None, Gio.DBusSignalFlags.NONE, on_response)
    proxy = Gio.DBusProxy.new_sync(bus, Gio.DBusProxyFlags.NONE, None,
                                   'org.freedesktop.portal.Desktop',
                                   '/org/freedesktop/portal/desktop',
                                   'org.freedesktop.portal.Screenshot', None)
    proxy.call_sync('Screenshot', GLib.Variant('(sa{sv})', ('', {
        'handle_token': GLib.Variant('s', token),
        'interactive': GLib.Variant('b', False),
    })), Gio.DBusCallFlags.NONE, -1, None)
    GLib.timeout_add_seconds(20, loop.quit)
    loop.run()
    if result.get('code') != 0 or not result.get('uri'):
        raise RuntimeError('the desktop portal refused the screenshot (code %s)' % result.get('code'))
    return urllib.parse.urlparse(result['uri']).path


def build_eight_hours(path):
    store = Store(path)
    try:
        sid = store.start('Eight-hour synthetic capture', time.time(), 2, True, ())
        buses = ('00000000:01:00.0', '00000000:05:00.0')
        rows = []
        for t in range(0, 28801, 2):
            rows.append((sid, float(t), 'GPU-a', buses[0], 'NVIDIA GeForce RTX 3050', 5, 100, 6144, 30, 9))
            rows.append((sid, float(t), 'GPU-b', buses[1], 'NVIDIA GeForce RTX 3050', 40, 3000, 6144, 45, 30))
        rows.append((sid, 18001.0, 'GPU-a', buses[0], 'NVIDIA GeForce RTX 3050', 99, 6100, 6144, 72, 130))
        store.db.executemany('INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?)', rows)
        store.db.executemany('INSERT OR IGNORE INTO devices(session,gpu,bus,name) VALUES (?,?,?,?)',
                             [(sid, 'GPU-a', buses[0], 'NVIDIA GeForce RTX 3050'),
                              (sid, 'GPU-b', buses[1], 'NVIDIA GeForce RTX 3050')])
        store.db.commit()
        store.rebuild_rollups(sid)
        for source in ('NVIDIA', 'Session'):
            store.note_source(sid, source, 'stopped')
        store._close_sources(sid, {})
        store.finish(sid, 28800)
        return sid
    finally:
        store.close()


def crop_to_window(full_path, box, out_path):
    from PIL import Image
    image = Image.open(full_path)
    left, top, width, height = box
    # The portal captures physical pixels; Tk reports logical ones.
    screen_logical = tk.Tk().winfo_screenwidth()
    scale = image.width / float(screen_logical) if screen_logical else 1.0
    crop = image.crop((int(left * scale), int(top * scale),
                       int((left + width) * scale), int((top + height) * scale)))
    out = pathlib.Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    crop.save(out)
    return out, crop.size


def click_at(root, seconds, duration):
    """Put the playhead on a moment, the same way a user click does."""
    canvas = next(w for w in widgets(root) if w.winfo_class() == 'Canvas')
    width = max(canvas.winfo_width(), 480)
    left, right = 130, width - 13
    x = left + int((right - left) * min(max(seconds / max(duration, 1), 0), 1))
    canvas.event_generate('<Button-1>', x=x, y=120)


def widgets(w):
    return [w] + [n for child in w.winfo_children() for n in widgets(child)]


def run(out_path, db_path, example, seek=None, duration=120):
    original = tk.Tk.mainloop

    def guarded(root):
        def shoot():
            try:
                root.update_idletasks()
                root.lift()
                root.update()
                if seek is not None:
                    click_at(root, seek, duration)
                    root.update()
                box = (root.winfo_rootx(), root.winfo_rooty(),
                       root.winfo_width(), root.winfo_height())
                shot = portal_screenshot()
                try:
                    path, size = crop_to_window(shot, box, out_path)
                    print('wrote %s %sx%s from %s' % (path, size[0], size[1], os.path.basename(shot)))
                finally:
                    if os.path.basename(shot).startswith('Screenshot-'):
                        try:
                            os.unlink(shot)
                        except OSError:
                            pass
            finally:
                root.quit()
                root.destroy()

        root.geometry('1100x800')
        root.after(int(1.6 * 1000), shoot)
        original(root)

    tk.Tk.mainloop = guarded
    try:
        return main(['--db', db_path] + (['--example'] if example else []))
    finally:
        tk.Tk.mainloop = original


def main_cli(argv):
    out = pathlib.Path(argv[1])
    eight = '--build-eight-hours' in argv
    seek = None
    if '--seek' in argv:
        seek = float(argv[argv.index('--seek') + 1])
    duration = 28800 if eight else 120
    with tempfile.TemporaryDirectory() as tmp:
        db = pathlib.Path(tmp) / 'shot.sqlite3'
        example = True
        if eight:
            build_eight_hours(db)
            example = False
        return run(out, str(db), example, seek, duration)


if __name__ == '__main__':
    code = main_cli(sys.argv)
    sys.stdout.flush()
    os._exit(code)  # Tk leaves a pending timer after destroy; do not wait for it
