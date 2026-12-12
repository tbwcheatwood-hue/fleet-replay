#!/usr/bin/env python3
"""Capture a screenshot of the Fleet Replay window only.

The Wayland desktop refuses a direct X11 grab, so this asks the desktop portal
for one screenshot, crops it to the app window, writes that crop, and deletes
the full-screen file the portal produced. Nothing else on the screen is kept.

Display scaling is the hard part: Tk may report window geometry in logical
pixels while the portal hands back physical pixels (125 %, 150 %, 200 %). The
crop therefore tries every candidate scale and keeps the rectangle that really
contains the app's own accent colour, so a wrong scale cannot silently crop the
neighbouring desktop.

Usage:
    python3 tools/capture_window.py OUT.png [--db PATH] [--seek SECONDS]
                                       [--brush START END]
    python3 tools/capture_window.py OUT.png --build-eight-hours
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

ACCENT = (0x6e, 0xeb, 0xdc)      # the Record button colour in fleet_replay.py
ACCENT_TOLERANCE = 26
ACCENT_MIN_PIXELS = 3


def candidate_rects(box, image_size, screen_sizes):
    """Every rectangle worth trying for one window box, in image pixels."""
    left, top, width, height = box
    scales = []
    for size in screen_sizes:
        if size and size > 0:
            scales.append(image_size[0] / float(size))
    # Tk reports either logical or physical pixels. The derived scale covers the
    # first case; 1.0 covers the second, where the window box is already physical.
    scales.append(1.0)
    rects = []
    for scale in scales:
        rect = (round(left * scale), round(top * scale),
                round((left + width) * scale), round((top + height) * scale))
        if rect[0] < 0 or rect[1] < 0 or rect[2] > image_size[0] or rect[3] > image_size[1]:
            continue
        if rect[2] - rect[0] < 40 or rect[3] - rect[1] < 40:
            continue
        if rect not in rects:
            rects.append(rect)
    return rects


def looks_like_app(image, rect):
    """True when the crop's top band holds the app's accent colour."""
    crop = image.crop(rect).convert('RGB')
    band = crop.crop((0, 0, crop.width, max(1, int(crop.height * 0.16))))
    if band.width == 0 or band.height == 0:
        return False
    step_x = max(1, band.width // 220)
    step_y = max(1, band.height // 40)
    hits = 0
    for y in range(0, band.height, step_y):
        for x in range(0, band.width, step_x):
            r, g, b = band.getpixel((x, y))
            if (abs(r - ACCENT[0]) <= ACCENT_TOLERANCE
                    and abs(g - ACCENT[1]) <= ACCENT_TOLERANCE
                    and abs(b - ACCENT[2]) <= ACCENT_TOLERANCE):
                hits += 1
                if hits >= ACCENT_MIN_PIXELS * 8:
                    return True
    return hits >= ACCENT_MIN_PIXELS


def choose_rect(image, box, screen_sizes):
    """The crop that contains the app window, or the best available candidate."""
    rects = candidate_rects(box, image.size, screen_sizes)
    for rect in rects:
        if looks_like_app(image, rect):
            return rect
    return rects[0] if rects else None


def crop_to_window(full_path, box, out_path, screen_sizes):
    from PIL import Image
    image = Image.open(full_path)
    rect = choose_rect(image, box, screen_sizes)
    if rect is None:
        raise RuntimeError('the screenshot does not contain the app window')
    crop = image.crop(rect)
    out = pathlib.Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    crop.save(out)
    return out, crop.size, rect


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


def widgets(w):
    return [w] + [n for child in w.winfo_children() for n in widgets(child)]


def brush_at(root, start, end, duration):
    """Drag a range on the minimap, the same way a user does."""
    mini = [w for w in widgets(root) if w.winfo_class() == 'Canvas'][1]
    width = max(mini.winfo_width(), 320)
    left, right = 8, width - 8
    to_x = lambda s: left + int((right - left) * min(max(s / max(duration, 1), 0), 1))
    a, b = to_x(start), to_x(end)
    mini.event_generate('<Button-1>', x=a, y=26)
    mini.event_generate('<B1-Motion>', x=b, y=26)
    mini.event_generate('<ButtonRelease-1>', x=b, y=26)


def click_at(root, seconds, duration):
    """Put the playhead on a moment, the same way a user click does."""
    canvas = next(w for w in widgets(root) if w.winfo_class() == 'Canvas')
    width = max(canvas.winfo_width(), 480)
    left, right = 130, width - 13
    x = left + int((right - left) * min(max(seconds / max(duration, 1), 0), 1))
    canvas.event_generate('<Button-1>', x=x, y=120)


def run(out_path, db_path, example, seek=None, duration=120, brush=None, geometry=None):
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
                if brush is not None:
                    brush_at(root, brush[0], brush[1], duration)
                    root.update()
                box = (root.winfo_rootx(), root.winfo_rooty(),
                       root.winfo_width(), root.winfo_height())
                shot = portal_screenshot()
                try:
                    screen = root.winfo_screenwidth()   # the root we already have
                    path, size, rect = crop_to_window(shot, box, out_path, (screen,))
                    print('wrote %s %sx%s (window %s, crop %s)'
                          % (path, size[0], size[1], box, rect))
                finally:
                    if os.path.basename(shot).startswith('Screenshot-'):
                        try:
                            os.unlink(shot)
                        except OSError:
                            pass
            finally:
                root.quit()
                root.destroy()

        if geometry:
            root.geometry(geometry)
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
    seek = float(argv[argv.index('--seek') + 1]) if '--seek' in argv else None
    brush = None
    if '--brush' in argv:
        at = argv.index('--brush')
        brush = (float(argv[at + 1]), float(argv[at + 2]))
    geometry = argv[argv.index('--geometry') + 1] if '--geometry' in argv else None
    duration = 28800 if eight else 120
    with tempfile.TemporaryDirectory() as tmp:
        db = pathlib.Path(tmp) / 'shot.sqlite3'
        example = True
        if eight:
            build_eight_hours(db)
            example = False
        return run(out, str(db), example, seek, duration, brush, geometry)


if __name__ == '__main__':
    code = main_cli(sys.argv)
    sys.stdout.flush()
    os._exit(code)  # Tk leaves a pending timer after destroy; do not wait for it
