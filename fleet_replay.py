#!/usr/bin/env python3
"""Native desktop and CLI entry points for Fleet Replay."""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime
import sqlite3
import sys
import time

from replay_core import (COLLECTORS, Recorder, Setup, SchemaTooNew, Store, VERSION, WindowCache,
                         add_demo, bucket_series, capture_status, default_db, export_csv,
                         source_summary, validate_origin)

BG, PANEL, RAISED = '#0b1018','#111a27','#162233'
TEXT, MUTED, DIM, GRID = '#e6edf6','#a0b0c6','#788ca6','#27374b'
CYAN, VIOLET, AMBER, RED = '#6eebdc','#afb2ff','#ffc36a','#ff8b91'
EVENT_COLOR = {'Session':AMBER,'NVIDIA':RED,'LM Studio':VIOLET,'Ollama':VIOLET,'Temu Borg':CYAN}
ZOOMS = {'Entire session':None, '2 minute window':120, '30 second window':30}


def fmt_time(seconds, millis=False):
    seconds = max(0,float(seconds))
    m,s=divmod(int(seconds),60)
    h,m=divmod(m,60)
    return (f'{h:02d}:' if h else '')+f'{m:02d}:{s:02d}'+(f'.{int(seconds*10)%10}' if millis else '')


def amount(value, suffix='', digits=0):
    return '—' if value is None else f'{value:.{digits}f}{suffix}'


def run_gui(path, options):
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    class FleetApp:
        def __init__(self,root):
            self.root, self.path = root,path
            self.store=Store(path)
            self.rec, self.sid, self.selected = None,None,None
            self.cursor,self.duration,self.left,self.right=0,0,0,1
            self.selection,self.brush=None,None
            self.playing,self.follow,self.quitting=False,False,False
            self.play_clock=time.monotonic()
            self.samples, self.ev, self.session_ids = [],[],[]
            self.rows, self.times, self.pci, self.detail_ids = {},{},{},{}
            self.devices, self.names, self.cache = [],{},WindowCache()
            self.revision, self.coarse, self.bucket = 0,False,0.0
            self.coarse_source = 'samples'
            self.loading=False
            self.draw_pending=None

            root.title('Fleet Replay')
            root.geometry('1100x820')
            root.minsize(840,700)
            root.configure(bg=BG)
            style=ttk.Style(root)
            style.theme_use('clam')
            style.configure('.',background=PANEL,foreground=TEXT,font=('TkDefaultFont',10),borderwidth=0)
            style.configure('TButton',background=RAISED,foreground=TEXT,padding=(11,7),borderwidth=0)
            style.map('TButton',background=[('disabled',PANEL),('active','#26394f')],
                      foreground=[('disabled',DIM)])
            style.configure('Accent.TButton',background=CYAN,foreground=BG)
            style.map('Accent.TButton',background=[('disabled',RAISED),('active','#9df9ed')],
                      foreground=[('disabled',DIM)])
            style.configure('TCombobox',fieldbackground=RAISED,background=RAISED,arrowcolor=TEXT)
            style.map('TCombobox',fieldbackground=[('readonly',RAISED)],foreground=[('readonly',TEXT)])
            style.configure('Vertical.TScrollbar',background=RAISED,troughcolor=BG,arrowcolor=DIM,bordercolor=PANEL,lightcolor=RAISED,darkcolor=RAISED)
            style.configure('Treeview',background=PANEL,fieldbackground=PANEL,foreground=TEXT,rowheight=25)
            style.configure('Treeview.Heading',background=RAISED,foreground=MUTED,relief='flat')
            style.map('Treeview',background=[('selected','#254050')])
            self._layout()
            self.refresh_sessions()
            root.protocol('WM_DELETE_WINDOW',self.close)
            root.bind('<space>',self.short_play)
            root.bind('<Left>',lambda e:self.nudge(e,-1))
            root.bind('<Right>',lambda e:self.nudge(e,1))
            root.bind('<Home>',lambda e:self.go(e,0))
            root.bind('<End>',lambda e:self.go(e,self.duration))
            root.after(70,self.tick)

        def label(self,parent,**kw):
            return tk.Label(parent,bg=kw.pop('bg',BG),fg=kw.pop('fg',TEXT),anchor=kw.pop('anchor','w'),**kw)

        def _layout(self):
            head=tk.Frame(self.root,bg=BG,padx=22,pady=14)
            head.pack(fill='x')
            brand=tk.Frame(head,bg=BG)
            brand.pack(side='left')
            self.label(brand,text='FLEET REPLAY',font=('TkDefaultFont',20,'bold')).pack(anchor='w')
            self.label(brand,text='LOCAL GPU & INFERENCE FLIGHT RECORDER',fg=DIM,font=('TkDefaultFont',8,'bold')).pack(anchor='w')
            buttons=tk.Frame(head,bg=BG)
            buttons.pack(side='right')
            self.b_record=ttk.Button(buttons,text='●  Record',style='Accent.TButton',command=self.record)
            self.b_stop=ttk.Button(buttons,text='■  Stop',command=self.stop,state='disabled')
            self.b_mark=ttk.Button(buttons,text='+  Marker',command=self.marker,state='disabled')
            self.b_demo=ttk.Button(buttons,text='Example',command=self.demo)
            for b in (self.b_record,self.b_stop,self.b_mark,self.b_demo): b.pack(side='left',padx=(5,0))

            shell=tk.Frame(self.root,bg=BG,padx=18)
            shell.pack(fill='both',expand=True)
            side=tk.Frame(shell,bg=PANEL,padx=10,pady=12,width=208)
            side.pack(side='left',fill='y',padx=(0,10))
            side.pack_propagate(False)
            self.label(side,text='CAPTURES',fg=MUTED,bg=PANEL,font=('TkDefaultFont',9,'bold')).pack(fill='x',pady=(0,9))
            self.listbox=tk.Listbox(side,bg=PANEL,fg=TEXT,selectbackground='#234353',selectforeground=TEXT,
                                    relief='flat',highlightthickness=0,borderwidth=0,exportselection=False,
                                    font=('TkDefaultFont',10),activestyle='none')
            self.listbox.pack(fill='both',expand=True)
            self.listbox.bind('<<ListboxSelect>>',self.pick_session)
            self.b_export=ttk.Button(side,text='Export CSV',command=self.export,state='disabled')
            self.b_export.pack(fill='x',pady=(9,0))

            work=tk.Frame(shell,bg=PANEL,padx=11,pady=10)
            work.pack(side='left',fill='both',expand=True)
            info=tk.Frame(work,bg=PANEL)
            info.pack(fill='x')
            self.title=self.label(info,bg=PANEL,font=('TkDefaultFont',14,'bold'),text='No capture selected')
            self.title.pack(side='left')
            self.state=self.label(info,bg=PANEL,font=('TkDefaultFont',9,'bold'),fg=MUTED,text='READY')
            self.state.pack(side='right')
            self.clock=self.label(work,bg=PANEL,fg=CYAN,font=('TkFixedFont',17,'bold'),text='00:00.0')
            self.clock.pack(fill='x',pady=(5,1))
            self.source_line=self.label(work,bg=PANEL,fg=DIM,font=('TkDefaultFont',8),text='Sources: —')
            self.source_line.pack(fill='x')

            chart=tk.Frame(work,bg=BG)
            chart.pack(fill='both',expand=True,pady=(4,5))
            self.canvas=tk.Canvas(chart,bg=BG,highlightthickness=0,cursor='crosshair',height=200)
            scroll=ttk.Scrollbar(chart,orient='vertical',command=self.canvas.yview)
            self.canvas.configure(yscrollcommand=scroll.set)
            self.canvas.pack(side='left',fill='both',expand=True)
            scroll.pack(side='right',fill='y')
            self.canvas.bind('<Configure>',lambda _:self.redraw())
            self.canvas.bind('<Button-1>',self.seek)
            self.canvas.bind('<B1-Motion>',self.seek)
            self.canvas.bind('<MouseWheel>',lambda e:self.canvas.yview_scroll(-1 if e.delta>0 else 1,'units'))
            self.canvas.bind('<Button-4>',lambda _:self.canvas.yview_scroll(-1,'units'))
            self.canvas.bind('<Button-5>',lambda _:self.canvas.yview_scroll(1,'units'))

            # Minimap: the whole capture in one strip, with a brush for ranges.
            mini=tk.Frame(work,bg=BG)
            mini.pack(fill='x',pady=(0,5))
            self.mini=tk.Canvas(mini,bg=PANEL,highlightthickness=0,height=56,cursor='sb_h_double_arrow')
            self.mini.pack(fill='x')
            self.mini.bind('<Configure>',lambda _:self.redraw())
            self.mini.bind('<Button-1>',self.brush_start)
            self.mini.bind('<B1-Motion>',self.brush_move)
            self.mini.bind('<ButtonRelease-1>',self.brush_end)
            self.mini.bind('<Double-Button-1>',self.brush_clear)

            transport=tk.Frame(work,bg=PANEL)
            transport.pack(fill='x',pady=(2,5))
            self.b_play=ttk.Button(transport,text='▶  Replay',command=self.play,state='disabled')
            self.b_play.pack(side='left')
            self.b_live=ttk.Button(transport,text='↦  Live edge',command=self.live,state='disabled')
            self.b_live.pack(side='left',padx=5)
            self.zoom=tk.StringVar(value='Entire session')
            zoom=ttk.Combobox(transport,textvariable=self.zoom,values=list(ZOOMS)+['Selection'],width=16,state='readonly')
            zoom.pack(side='right')
            zoom.bind('<<ComboboxSelected>>',self.set_zoom)
            self.label(transport,text='GPU utilization',bg=PANEL,fg=CYAN,font=('TkDefaultFont',9)).pack(side='left',padx=(6,7))
            self.label(transport,text='VRAM used',bg=PANEL,fg=VIOLET,font=('TkDefaultFont',9)).pack(side='left')

            self.readout=self.label(work,bg=PANEL,fg=MUTED,justify='left',font=('TkFixedFont',9),text='Select a capture or load the example.')
            self.readout.pack(fill='x',pady=(2,5))
            events=tk.Frame(work,bg=PANEL)
            events.pack(fill='x')
            self.table=ttk.Treeview(events,columns=('time','source','event','ms'),show='headings',height=5,selectmode='browse')
            for name,label,width,stretch in [('time','Time',62,False),('source','Source',91,False),
                                              ('event','Evidence near playhead',340,True),('ms','Elapsed',79,False)]:
                self.table.heading(name,text=label,anchor='w')
                self.table.column(name,width=width,stretch=stretch,anchor='w')
            self.table.pack(fill='x')
            self.table.bind('<Double-1>',self.jump_event)
            self.table.bind('<Return>',self.jump_event)

            self.status=self.label(self.root,text='Click or drag the timeline. Drag the strip under the chart to pick a range, double-click it to clear. Space replays, ←/→ step.',fg=MUTED,padx=20,pady=8,font=('TkDefaultFont',9))
            self.status.pack(fill='x')

        def banner(self,msg):
            self.status.config(text=msg)

        def refresh_sessions(self, select=None):
            rows=self.store.sessions()
            select=select if select is not None else self.sid
            self.session_ids=[r['id'] for r in rows]
            self.loading=True
            self.listbox.delete(0,'end')
            for row in rows:
                tag='◇ ' if row['demo'] else ('● ' if self.rec and row['id']==self.rec.sid else '  ')
                self.listbox.insert('end',tag+row['name'])
            if rows:
                index=self.session_ids.index(select) if select in self.session_ids else 0
                self.listbox.selection_set(index)
                self.listbox.see(index)
                if self.sid!=self.session_ids[index]: self.load(self.session_ids[index])
            self.loading=False

        def pick_session(self,_):
            choose=self.listbox.curselection()
            if choose and not self.loading and self.sid!=self.session_ids[choose[0]]:
                self.load(self.session_ids[choose[0]])

        def load(self,sid):
            self.sid,self.cursor,self.playing=sid,0,False
            self.selection,self.brush=None,None
            self.zoom.set('Entire session')
            self.follow=bool(self.rec and self.rec.sid==sid)
            self.b_play.config(text='▶  Replay',state='normal')
            self.b_export.config(state='normal')
            self.cache.clear()
            self.update_data()
            if not self.devices and not self.revision: self.banner('Waiting for the first data point.')
            self.redraw()

        def update_data(self):
            # Bounded: one session row, one device list, one newest-sample probe.
            # Samples and events load per viewport in load_window().
            self.selected=self.store.session(self.sid)
            self.revision=self.store.latest(self.sid)
            devices=self.store.devices(self.sid)
            self.devices=[d['gpu'] for d in devices]
            self.names={d['gpu']:d['name'] for d in devices}
            self.pci={d['gpu']:d['bus'].removeprefix('00000000:') for d in devices}
            summary=source_summary(self.store,self.sid)
            if summary: self.source_line.config(text='Sources  ·  '+'  ·  '.join(summary))
            end=self.revision
            live=self.rec and self.rec.sid==self.sid and not self.rec.done.is_set()
            self.duration=max(end,self.rec.elapsed() if live else (self.selected['duration'] or 0))
            if self.selection: self.selection=(self.selection[0],min(self.selection[1],max(self.duration,0.5)))
            if self.follow: self.cursor=self.duration
            self.title.config(text=self.selected['name'])
            if self.selected['demo']: mode,fg='SYNTHETIC EXAMPLE',AMBER
            elif live: mode,fg=('STOPPING' if self.rec.stop_event.is_set() else '● RECORDING'),RED
            elif self.selected['end'] is None: mode,fg='INCOMPLETE CAPTURE',AMBER
            else: mode,fg='SAVED CAPTURE',MUTED
            self.state.config(text=mode,fg=fg)
            self.b_live.config(state='normal' if live else 'disabled')

        def setup_dialog(self):
            win=tk.Toplevel(self.root,bg=PANEL)
            win.title('Start recording')
            win.transient(self.root); win.grab_set()
            win.columnconfigure(1,weight=1)
            result=[]
            name=tk.StringVar(value='Session '+datetime.now().strftime('%H:%M'))
            interval=tk.StringVar(value='2')
            inputs=[]
            self.label(win,text='New capture',bg=PANEL,font=('TkDefaultFont',15,'bold')).grid(row=0,column=0,columnspan=2,sticky='ew',padx=14,pady=(14,6))
            self.label(win,text='Name',bg=PANEL).grid(row=1,column=0,sticky='w',padx=14,pady=4)
            name_entry=ttk.Entry(win,textvariable=name,width=35)
            name_entry.grid(row=1,column=1,sticky='ew',padx=14,pady=4)
            self.label(win,text='GPU poll (seconds)',bg=PANEL).grid(row=2,column=0,sticky='w',padx=14,pady=4)
            ttk.Entry(win,textvariable=interval,width=12).grid(row=2,column=1,sticky='w',padx=14,pady=4)
            self.label(win,text='Optional local sources · enable only the servers you want to sample',bg=PANEL,fg=MUTED).grid(row=3,column=0,columnspan=2,sticky='w',padx=14,pady=(10,4))
            initial=dict(options.services)
            for row,(provider,(port,_,_)) in enumerate(COLLECTORS.items(),4):
                check=tk.BooleanVar(value=provider in initial)
                addr=tk.StringVar(value=initial.get(provider,f'http://127.0.0.1:{port}'))
                inputs.append((provider,check,addr))
                ttk.Checkbutton(win,text=provider,variable=check).grid(row=row,column=0,sticky='w',padx=14,pady=4)
                ttk.Entry(win,textvariable=addr,width=29).grid(row=row,column=1,sticky='ew',padx=14,pady=4)
            error=self.label(win,bg=PANEL,fg=RED,wraplength=430,justify='left')
            error.grid(row=7,column=0,columnspan=2,sticky='ew',padx=14)
            def submit():
                try:
                    n=float(interval.get())
                    if not 0.5<=n<=30: raise ValueError('Use a sampling interval between 0.5 and 30 seconds.')
                    services=tuple((p,a.get().strip()) for p,c,a in inputs if c.get())
                    for p,addr in services: validate_origin(addr)
                    result.append((name.get(),Setup(n,services)))
                    win.destroy()
                except ValueError as e:
                    error.config(text=str(e))
            ttk.Button(win,text='Start capture',style='Accent.TButton',command=submit).grid(row=8,column=1,sticky='e',padx=14,pady=(8,14))
            ttk.Button(win,text='Cancel',command=win.destroy).grid(row=8,column=0,sticky='w',padx=14,pady=(8,14))
            win.bind('<Return>',lambda _:submit())
            win.bind('<Escape>',lambda _:win.destroy())
            name_entry.focus_set()
            win.wait_window()
            return result[0] if result else None

        def record(self):
            data=self.setup_dialog()
            if not data: return
            try: self.rec=Recorder(self.path,*data)
            except (OSError,ValueError,sqlite3.Error,SchemaTooNew) as e:
                messagebox.showerror('Could not start capture',str(e),parent=self.root)
                return
            self.b_record.config(state='disabled')
            self.b_stop.config(state='normal')
            self.b_mark.config(state='normal')
            self.refresh_sessions(self.rec.sid)
            self.banner('Recording locally. Use a marker just before reproducing a slowdown.')
            self.root.after(600,self.monitor)

        def stop(self):
            if self.rec:
                self.rec.stop()
                self.b_stop.config(state='disabled')
                self.b_mark.config(state='disabled')
                self.banner('Stopping collectors and saving the capture…')

        def monitor(self):
            if not self.rec: return
            if self.rec.done.is_set():
                err=self.rec.error
                self.rec=None
                self.b_record.config(state='normal')
                self.b_stop.config(state='disabled')
                self.b_mark.config(state='disabled')
                self.follow=False
                self.refresh_sessions(self.sid)
                if self.sid: self.update_data()
                self.banner('Capture saved.' if not err else 'Capture ended: '+err)
                self.redraw()
                if self.quitting: self.close()
                return
            if self.sid==self.rec.sid:
                self.update_data()
                self.redraw()
            self.root.after(700,self.monitor)

        def marker(self):
            if not self.rec or self.rec.stop_event.is_set(): return
            note=simpledialog.askstring('Add marker','What is happening right now?',parent=self.root)
            if note and note.strip() and self.rec and not self.rec.stop_event.is_set():
                self.store.event(self.rec.sid,self.rec.elapsed(),'Session','marker',note)
                if self.sid==self.rec.sid: self.update_data(); self.redraw()

        def demo(self):
            prior=next((r for r in self.store.sessions() if r['demo']),None)
            sid=prior['id'] if prior else add_demo(self.store)
            self.refresh_sessions(sid)
            self.banner('Synthetic example. Try the 01:06 marker, then compare both GPU rows.')

        def export(self):
            if not self.sid: return
            out=filedialog.asksaveasfilename(title='Export the selected capture',defaultextension='.csv',
                                            filetypes=[('CSV','*.csv')],initialfile=f'fleet-replay-{self.sid}.csv')
            if not out: return
            try:
                export_csv(self.store,self.sid,out)
                self.banner('CSV exported. It includes captured model names and your markers.')
            except (OSError,ValueError,sqlite3.Error) as e:
                messagebox.showerror('Could not export capture',str(e),parent=self.root)

        def play(self):
            if not self.sid: return
            self.follow=False
            if not self.playing and self.cursor>=self.duration: self.cursor=0
            self.playing=not self.playing
            self.play_clock=time.monotonic()
            self.b_play.config(text='Ⅱ  Pause' if self.playing else '▶  Replay')
            self.redraw()

        def short_play(self,e):
            if e.widget is self.canvas or e.widget is self.root:
                self.play()
                return 'break'

        def go(self,e,t):
            if e and e.widget not in (self.root,self.canvas): return
            self.follow,self.playing=False,False
            self.b_play.config(text='▶  Replay')
            self.cursor=max(0,min(self.duration,t))
            self.redraw()
            return 'break'

        def nudge(self,e,step):
            return self.go(e,self.cursor+step)

        def live(self):
            self.follow,self.playing=True,False
            self.b_play.config(text='▶  Replay')
            self.cursor=self.duration
            self.redraw()

        def tick(self):
            if self.playing:
                now=time.monotonic()
                self.cursor=min(self.duration,self.cursor+now-self.play_clock)
                self.play_clock=now
                if self.cursor>=self.duration:
                    self.playing=False
                    self.b_play.config(text='▶  Replay')
                self.redraw()
            self.root.after(70,self.tick)

        def seek(self,e):
            self.canvas.focus_set()
            g0,g1=self.plot
            t=self.left+(e.x-g0)/max(g1-g0,1)*(self.right-self.left)
            if g0 <= e.x <= g1:
                self.go(None,t)

        def jump_event(self,e):
            sel=self.table.selection()
            if sel and sel[0] in self.detail_ids:
                self.go(None,self.detail_ids[sel[0]])
                return 'break'

        def load_window(self,left,right,pixels):
            """One bounded viewport fetch per (session, revision, range). Cached."""
            key=(self.sid,self.revision,round(left,3),round(right,3),int(max(pixels,2)))
            data=self.cache.get(key)
            if data is None:
                # Bound the rows by the pixels we can draw: about one row per pixel per card.
                rows,truncated=self.store.window(self.sid,left,right,limit=max(64,int(pixels)*2))
                coarse,bucket=truncated,0.0
                if truncated:
                    # Too many rows to send: one min/max envelope row per pixel.
                    bucket=max((right-left)/max(pixels,2),1.0)
                    rows=[]
                    for r in self.store.envelope(self.sid,left,right,bucket):
                        mid=(r['t0']+r['t1'])/2
                        for util,used in ((r['util_lo'],r['used_lo']),(r['util_hi'],r['used_hi'])):
                            rows.append({'gpu':r['gpu'],'t':mid,'util':util,'used':used,
                                         'total':r['total'],'temp':None,'watts':None})
                    rows.sort(key=lambda r:(r['t'],r['gpu']))
                else:
                    rows=[dict(r) for r in rows]
                events,_=self.store.events_window(self.sid,left,right)
                data=self.cache.put(key,(rows,[dict(e) for e in events],coarse,bucket,
                                       self.store.last_envelope_source if coarse else 'samples'))
            rows,events,coarse,bucket,source=data
            self.coarse,self.bucket,self.coarse_source=coarse,bucket,source
            self.ev=events
            by={gpu:[] for gpu in self.devices}
            for r in rows:
                gpu=r['gpu']
                if gpu not in by:
                    # A capture without device rows still gets its lanes.
                    by[gpu]=[]
                    self.names.setdefault(gpu,r.get('name') or gpu)
                    self.pci.setdefault(gpu,(r.get('bus') or '—').removeprefix('00000000:'))
                by[gpu].append(r)
            self.rows=by
            self.times={g:[r['t'] for r in rr] for g,rr in by.items()}

        def redraw(self):
            if self.draw_pending is None:
                self.draw_pending=self.root.after_idle(self.draw)

        def draw(self):
            self.draw_pending=None
            c=self.canvas
            c.delete('all')
            width=max(c.winfo_width(),480)
            self.plot=(130,width-13)
            g0,g1=self.plot
            c.configure(scrollregion=(0,0,width,c.winfo_height()))
            if self.sid is None:
                c.create_text(width/2,95,text='A black box for your AI rig',font=('TkDefaultFont',17,'bold'),fill=TEXT)
                c.create_text(width/2,126,text='Record your GPUs or open the synthetic example.',fill=MUTED)
                return

            span=ZOOMS.get(self.zoom.get())
            whole=max(self.duration,1)
            if self.selection and self.selection[1]>self.selection[0]:
                self.left,self.right=self.selection
                if self.zoom.get()!='Selection': self.zoom.set('Selection')
            elif span is None or span>=whole: self.left,self.right=0,whole
            else:
                self.left=max(0,min(whole-span,self.cursor-span/2))
                self.right=self.left+span
            left,right=self.left,self.right
            self.load_window(left,right,g1-g0)
            relative=lambda t:g0+(t-left)/(right-left)*(g1-g0)
            gpu_count=len(self.rows)
            lanes=[('Models',lambda e:e['source'] in ('LM Studio','Ollama')),
                   ('Temu Borg',lambda e:e['source']=='Temu Borg'),
                   ('Markers',lambda e:e['source'] in ('Session','NVIDIA'))]
            bottom=24+max(1,gpu_count)*76+len(lanes)*30+8
            c.configure(scrollregion=(0,0,width,max(bottom,c.winfo_height())))
            tickstep=next((z for z in (.2,.5,1,2,5,10,15,30,60,120,300,600,1200,3600,7200)
                           if z>=(right-left)/max((g1-g0)//90,2)),7200)
            tick=math_ceil(left/tickstep)*tickstep
            while tick<=right+0.001:
                x=relative(min(tick,right))
                c.create_line(x,22,x,bottom,fill=GRID)
                c.create_text(x,12,text=fmt_time(tick,tickstep<1),fill=MUTED,font=('TkFixedFont',8),anchor='e' if g1-x < 20 else 'center')
                tick+=tickstep

            if not gpu_count:
                c.create_text(g0+9,56,text='No GPU samples in this capture',anchor='w',fill=MUTED)
            for i,(gpu,rr) in enumerate(self.rows.items()):
                y=26+i*76
                c.create_rectangle(1,y,width-2,y+69,fill=PANEL,outline='')
                c.create_line(g0,y+7,g0,y+61,fill=GRID)
                c.create_line(g0,y+61,g1,y+61,fill=GRID)
                label=self.names.get(gpu,gpu).replace('NVIDIA GeForce ','')
                c.create_text(10,y+23,text=label[:19],anchor='w',fill=TEXT,font=('TkDefaultFont',9,'bold'))
                c.create_text(10,y+42,text='PCI '+self.pci.get(gpu,'—'),anchor='w',fill=MUTED,font=('TkFixedFont',8))
                seq=self.times[gpu]
                lo=bisect_left(seq,left); hi=bisect_left(seq,right+1e-9)
                visible=rr[lo:hi]
                gap=max(3*self.selected['interval'],1.8) if not self.coarse else max(2.5*self.bucket,1.8)
                for color, values in [(VIOLET,((r['t'],(100*r['used']/r['total']) if r['used'] is not None and r['total'] else None) for r in visible)),
                                      (CYAN,((r['t'],r['util']) for r in visible))]:
                    for seg in bucket_series(values,left,right,g1-g0,gap):
                        coords=[p for t,v in seg for p in (relative(t),y+61-.52*max(0,min(v,100)))]
                        if len(coords)==2:
                            x,q=coords; c.create_oval(x-2,q-2,x+2,q+2,outline='',fill=color)
                        elif coords: c.create_line(*coords,fill=color,width=2)
            for i,(label,pred) in enumerate(lanes):
                y=25+max(1,gpu_count)*76+i*30
                c.create_rectangle(1,y,width-2,y+27,fill=PANEL,outline='')
                c.create_text(10,y+14,text=label,anchor='w',fill=MUTED,font=('TkDefaultFont',9,'bold'))
                c.create_line(g0,y+14,g1,y+14,fill=GRID)
                # At overview scale draw at most one marker per pixel/type; event table stays precise.
                used=set()
                for e in self.ev:
                    if not left<=e['t']<=right or not pred(e): continue
                    x=relative(e['t'])
                    color=RED if e['kind'] in ('unavailable','inference_error') else EVENT_COLOR[e['source']]
                    key=(int(x),color)
                    if key in used: continue
                    used.add(key)
                    c.create_polygon(x,y+7,x+5,y+14,x,y+21,x-5,y+14,fill=color,outline='')
            x=relative(self.cursor)
            c.create_line(x,21,x,bottom,fill=AMBER,width=2)
            c.create_polygon(x-5,21,x+5,21,x,28,fill=AMBER,outline='')
            self.clock.config(text=fmt_time(self.cursor,True)+'  /  '+fmt_time(self.duration,True))
            self.render_details()
            self.draw_minimap()

        def time_at_minimap(self,x):
            width=max(self.mini.winfo_width(),320)
            left,right=8,width-8
            return max(0,min(self.duration,(x-left)/max(right-left,1)*max(self.duration,1e-9)))

        def draw_minimap(self):
            """Whole-session overview plus the current range and the brush."""
            c=self.mini
            c.delete('all')
            width=max(c.winfo_width(),320)
            height=max(int(c.winfo_height()),20)
            if self.sid is None or self.duration<=0:
                c.create_text(10,height/2,anchor='w',fill=DIM,font=('TkDefaultFont',8),
                              text='Whole capture, one strip. Drag here to pick a range.')
                return
            left,right=8,width-8
            top,bottom=15,max(height-9,30)
            whole=max(self.duration,1)
            key=('mini',self.sid,self.revision,int(width))
            plotted=self.cache.get(key)
            if plotted is None:
                bucket=max(whole/max(right-left,2),1.0)
                series={}
                for row in self.store.envelope(self.sid,0,whole,bucket):
                    value=row['util_hi'] if row['util_hi'] is not None else row['util_lo']
                    series.setdefault(row['gpu'],[]).append(((row['t0']+row['t1'])/2,value))
                marks=[e['t'] for e in self.store.events_window(self.sid,0,whole,limit=400)[0]
                       if e['kind']=='marker']
                plotted=self.cache.put(key,(series,marks[:200]))
            series,marks=plotted
            for i,gpu in enumerate(sorted(series)):
                color=CYAN if i==0 else VIOLET
                coords=[p for t,v in series[gpu]
                        for p in (left+(t/whole)*(right-left),
                                  bottom-(max(0.0,min(v or 0.0,100.0)))/100*(bottom-top))]
                if len(coords)>=4: c.create_line(*coords,fill=color,width=1)
            c.create_text(left,6,anchor='nw',fill=DIM,font=('TkFixedFont',7),text='00:00')
            c.create_text(right,6,anchor='ne',fill=DIM,font=('TkFixedFont',7),text=fmt_time(whole))
            for t in marks:
                x=left+(t/whole)*(right-left)
                c.create_line(x,bottom-5,x,bottom,fill=AMBER)  # marker ticks, not full lines
            c.create_rectangle(left,top,right,bottom,outline=GRID)
            view0=left+(self.left/whole)*(right-left)
            view1=left+(self.right/whole)*(right-left)
            c.create_rectangle(view0,top,max(view1,view0+2),bottom,outline=DIM)
            if self.brush:
                a,b=sorted((min(self.brush),max(self.brush)))
                c.create_rectangle(a,top,b,bottom,outline=AMBER,fill=AMBER,stipple='gray12')
            if self.selection:
                s0=left+(self.selection[0]/whole)*(right-left)
                s1=left+(self.selection[1]/whole)*(right-left)
                c.create_rectangle(s0,top,s1,bottom,outline=AMBER,fill=AMBER,stipple='gray25')
                c.create_text((s0+s1)/2,6,anchor='n',fill=AMBER,font=('TkFixedFont',7),
                              text=fmt_time(self.selection[1]-self.selection[0],True))
            x=left+(self.cursor/whole)*(right-left)
            c.create_line(x,top,x,bottom,fill=TEXT,width=1)  # thin playhead, not a band

        def brush_start(self,e):
            if not self.sid or self.duration<=0: return
            self.mini.focus_set()
            self.brush=(e.x,e.x)
            self.redraw()

        def brush_move(self,e):
            if not self.brush: return
            self.brush=(self.brush[0],e.x)
            self.redraw()

        def brush_end(self,e):
            if not self.brush: return
            anchor=self.brush[0]
            self.brush=None
            if abs(e.x-anchor)<6:
                self.go(None,self.time_at_minimap(e.x))
                return
            lo,hi=sorted((self.time_at_minimap(anchor),self.time_at_minimap(e.x)))
            if hi-lo<0.5: return
            self.playing,self.follow=False,False
            self.b_play.config(text='▶  Replay')
            self.selection=(lo,hi)
            self.zoom.set('Selection')
            if not lo<=self.cursor<=hi: self.cursor=(lo+hi)/2
            self.redraw()
            self.banner('Showing %s. Drag the strip again for another range, double-click it to clear.'
                        % fmt_time(hi-lo,True))

        def brush_clear(self,_=None):
            self.selection,self.brush=None,None
            self.zoom.set('Entire session')
            self.redraw()
            self.banner('Showing the entire capture.')

        def set_zoom(self,_=None):
            if self.zoom.get()=='Selection':
                if not self.selection: self.zoom.set('Entire session')
            else:
                self.selection=None
            self.redraw()

        def render_details(self):
            items=[] if not self.coarse else ['coarse view: %gs buckets from %s, min–max shown, temperature and power not resampled' % (round(self.bucket,1), '10 s rollups' if self.coarse_source=='rollups' else 'raw samples')]
            limit=max(2*self.selected['interval'],1.3) if not self.coarse else max(2.5*self.bucket,1.3)
            for gpu,rr in self.rows.items():
                times=self.times[gpu]
                if not rr:
                    items.append(f'PCI {self.pci.get(gpu,"—")}  No sample in this window')
                    continue
                idx=bisect_left(times,self.cursor)
                candidates=rr[max(idx-1,0):min(idx+1,len(rr))]
                row=min(candidates,key=lambda r:abs(r['t']-self.cursor))
                if abs(row['t']-self.cursor)>limit:
                    items.append(f'PCI {self.pci.get(gpu,"—")}  No nearby sample')
                    continue
                items.append(f"PCI {self.pci.get(gpu,'—')}   {amount(row['util'],'% GPU'):>8}   {amount(row['used'],' MiB'):>10} / {amount(row['total'],' MiB'):>10}   {amount(row['temp'],' °C'):>6}   {amount(row['watts'],' W',1):>7}")
            self.readout.config(text='\n'.join(items[:4]) or 'No GPU readings. Provider and marker events can still be replayed.')
            closest=sorted(self.store.events_near(self.sid,self.cursor,60,5),key=lambda e:e['t'])
            keys=[str(e['id']) for e in closest]
            if keys==list(self.detail_ids): return
            self.detail_ids={str(e['id']):e['t'] for e in closest}
            self.table.delete(*self.table.get_children())
            for e in closest:
                self.table.insert('','end',iid=str(e['id']),values=(fmt_time(e['t'],True),e['source'],e['text'],amount(e['latency'],' ms')))

        def close(self):
            if self.rec:
                self.quitting=True
                self.stop()
                return
            self.store.close()
            self.root.destroy()

    from math import ceil as math_ceil
    root=tk.Tk()
    app=FleetApp(root)
    if getattr(options,'example',False):
        root.after_idle(app.demo)
    root.mainloop()


def main(argv=None):
    p=argparse.ArgumentParser(description='Fleet Replay, local GPU and inference session recorder')
    p.add_argument('--db',default=default_db(),help='SQLite file (default: your local app-data directory)')
    p.add_argument('--version',action='version',version=VERSION)
    p.add_argument('--example',action='store_true',help='open the desktop on the example capture')
    p.add_argument('--demo-only',action='store_true',help='write an example capture without a display')
    p.add_argument('--record',type=float,metavar='SECONDS',help='record without a GUI for this many seconds')
    p.add_argument('--name',default='Terminal capture')
    p.add_argument('--interval',type=float,default=2)
    for option,name in [('lm-studio','LM Studio'),('ollama','Ollama'),('temu-borg','Temu Borg')]:
        p.add_argument('--'+option,nargs='?',const=f'http://127.0.0.1:{COLLECTORS[name][0]}',metavar='ORIGIN')
    opt=p.parse_args(argv)
    opt.services=tuple((name,val) for name,val in [('LM Studio',opt.lm_studio),('Ollama',opt.ollama),('Temu Borg',opt.temu_borg)] if val)
    try:
        if opt.demo_only:
            s=Store(opt.db)
            try: print('Wrote synthetic capture',add_demo(s))
            finally: s.close()
        elif opt.record is not None:
            if not 0<opt.record<=28800: p.error('record duration must be greater than 0 and at most 28800 seconds')
            rec=Recorder(opt.db,opt.name,Setup(opt.interval,opt.services))
            try: rec.done.wait(opt.record)
            except KeyboardInterrupt: pass
            finally: rec.stop()
            rec.done.wait()
            s=Store(opt.db)
            try:
                print(f'Capture {rec.sid}: {len(s.readings(rec.sid))} GPU samples, {len(s.events(rec.sid))} events')
                for line in source_summary(s, rec.sid): print('  '+line)
                for e in s.events(rec.sid):
                    if e['kind'] in ('unavailable','stop_partial'): print(f"{e['source']}: {e['text']}",file=sys.stderr)
                status=capture_status(s, rec.sid)
            finally: s.close()
            if rec.error: raise RuntimeError(rec.error)
            return status
        else:
            run_gui(opt.db,opt)
    except SchemaTooNew as e:
        print('Fleet Replay:',e,file=sys.stderr)
        return 3
    except (OSError,sqlite3.Error,ValueError,RuntimeError,ImportError) as e:
        print('Fleet Replay:',e,file=sys.stderr)
        return 1
    return 0


if __name__=='__main__':
    sys.exit(main())
