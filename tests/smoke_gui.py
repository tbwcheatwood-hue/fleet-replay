"""Exercise the real Tk desktop entry under a display (e.g. Xvfb)."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import time
import tkinter as tk

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fleet_replay import main
from replay_core import Store

CAPTURE=os.environ.get('FLEET_REPLAY_SMOKE_PNG')


def widgets(w):
    return [w]+[n for child in w.winfo_children() for n in widgets(child)]


with tempfile.TemporaryDirectory() as d:
    path=Path(d)/'test.sqlite3'
    original=tk.Tk.mainloop
    errors=[]
    def guarded(root):
        def fail(e):
            errors.append(e)
            root.quit()

        def proceed(fn):
            def f():
                try: fn()
                except Exception as e: fail(e)
            return f

        def button(root,text):
            return next(w for w in widgets(root) if w.winfo_class()=='TButton' and w.cget('text')==text)

        def step1():
            chart=next(w for w in widgets(root) if w.winfo_class()=='Canvas')
            assert len(chart.find_all())>30
            gx=130+int((chart.winfo_width()-143)*66/120)
            chart.event_generate('<Button-1>',x=gx,y=114)
            root.after(100,proceed(step2))

        def step2():
            all_widgets=widgets(root)
            assert any(w.winfo_class()=='Label' and '01:0' in w.cget('text') and '02:00' in w.cget('text') for w in all_widgets)
            assert any(w.winfo_class()=='Label' and '6040 MiB' in w.cget('text') for w in all_widgets)
            tree=next(w for w in all_widgets if w.winfo_class()=='Treeview')
            assert any('8000 ms' in tree.item(item,'values') for item in tree.get_children())
            if CAPTURE:
                subprocess.run(['import','-window','root',CAPTURE],check=True)
            # Brush a range on the minimap: the chart must follow it.
            canvases=[w for w in all_widgets if w.winfo_class()=='Canvas']
            chart,mini=canvases[0],canvases[1]
            combo=next(w for w in all_widgets if w.winfo_class()=='TCombobox')
            mini.event_generate('<Button-1>',x=150,y=26)
            mini.event_generate('<B1-Motion>',x=400,y=26)
            mini.event_generate('<ButtonRelease-1>',x=400,y=26)
            root.update_idletasks()
            assert combo.get()=='Selection',combo.get()
            assert any(w.winfo_class()=='Label' and 'Showing 0' in w.cget('text') for w in widgets(root))
            # The chart must now start after 00:00, and go back when cleared.
            def ruler():
                return [chart.itemcget(i,'text') for i in chart.find_all() if chart.type(i)=='text']
            assert '00:00' not in ruler(),ruler()[:6]
            combo.set('Entire session')
            combo.event_generate('<<ComboboxSelected>>')
            root.update_idletasks()
            assert combo.get()=='Entire session',combo.get()
            assert '00:00' in ruler(),ruler()[:6]
            button(root,'▶  Replay').invoke()
            root.after(220,proceed(step3))

        def step3():
            button(root,'Ⅱ  Pause').invoke()
            button(root,'●  Record').invoke()

        def step4():
            button(root,'Start capture').invoke()
            root.after(900,proceed(step5))

        def step5():
            assert any(w.winfo_class()=='Label' and w.cget('text')=='● RECORDING' for w in widgets(root))
            button(root,'■  Stop').invoke()
            root.after(900,proceed(step6))

        def step6():
            assert any(w.winfo_class()=='Label' and w.cget('text')=='SAVED CAPTURE' for w in widgets(root))
            check=Store(path)
            try:
                capture=check.sessions()[0]
                assert not capture['demo'] and capture['end']
                assert any(e['kind']=='stop' for e in check.events(capture['id']))
            finally:
                check.close()
            root.destroy()

        root.report_callback_exception=lambda t,e,tb: fail(e)
        root.after(120,proceed(step1))
        root.after(750,proceed(step4))
        root.after(8000,lambda:fail(TimeoutError('GUI smoke exceeded timeout')))
        original(root)
    tk.Tk.mainloop=guarded
    try:
        assert main(['--db',str(path),'--example'])==0
        if errors: raise errors[0]
    finally:
        tk.Tk.mainloop=original
print('GUI: loaded example, scrubbed, inspected an event, brushed a range on the minimap, '
      'cleared it, replayed, recorded, stopped and reopened.')
