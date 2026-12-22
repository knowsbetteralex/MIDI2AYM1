"""Ordered AYM3 playlist and bank report for the studio."""
from __future__ import annotations

from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk

from .aym3 import MAX_PHRASES
from .bank_export import SPACECAN_LABELS, pack_aym3, source_magic
from .codec import frames_from_stream


class BankEditor:
    def __init__(self, app):
        self.app = app
        self.paths = []
        self.selected = 0
        self.limit = tk.StringVar(app.root, str(MAX_PHRASES))
        self.spacecan = tk.BooleanVar(app.root, False)
        self.report = self.report_revision = None
        self.limit.trace_add('write', self.changed)
        self.spacecan.trace_add('write', self.changed)

    def build(self):
        app = self.app
        self.tab = app._scroll_tab('bank')
        card = app._card(self.tab.content)
        card.pack(fill='x')
        toolbar = ttk.Frame(card, style='CardBody.TFrame')
        toolbar.pack(fill='x')
        for key, command in (('add_tracks', self.open), ('add_current', self.add_current),
                             ('up', lambda: self.move(-1)), ('down', lambda: self.move(1)),
                             ('remove', self.remove)):
            button = app._button(toolbar, key, command)
            button.pack(side='left', padx=(0, 6))
            if key == 'add_current':
                self.current_button = button
        table = ttk.Frame(card, style='CardBody.TFrame')
        table.pack(fill='x', pady=(12, 8))
        self.tree = ttk.Treeview(table, columns=('number', 'file', 'role'), show='headings',
                                 height=4, selectmode='browse')
        for key, title, width in [('number', '#', 50), ('file', app.tr('bank_file'), 250),
                                  ('role', app.tr('bank_label'), 212)]:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, stretch=(key == 'file'))
        scrollbar = ttk.Scrollbar(table, command=self.tree.yview)
        scrollbar.pack(side='right', fill='y')
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(fill='x', expand=True)
        self.tree.bind('<<TreeviewSelect>>', self.select)
        self.source = ttk.Label(card, style='CardMuted.TLabel', wraplength=620)
        self.source.pack(anchor='w')
        options = ttk.Frame(card, style='CardBody.TFrame')
        options.pack(fill='x', pady=(10, 0))
        profile = ttk.Checkbutton(options, text=app.tr('bank_spacecan'), variable=self.spacecan)
        profile.pack(side='left')
        app.mutable_controls.append(profile)
        app._entry(options, self.limit, 'bank:limit', width=5).pack(side='right')
        app._label(options, 'phrase_limit', 'CardMuted.TLabel').pack(side='right', padx=8)
        ttk.Label(card, textvariable=app.error_vars['bank'], style='Error.TLabel').pack(anchor='w')
        hint = app._label(card, 'bank_hint', 'CardMuted.TLabel', wraplength=620)
        hint.pack(anchor='w')

        def resize(event):
            for widget in (self.source, hint):
                widget.configure(wraplength=max(200, event.width - 36))

        card.bind('<Configure>', resize)
        self.refresh()

    @property
    def active(self):
        return self.app.notebook.select() == str(self.tab)

    def update_buttons(self):
        self.current_button.state(['disabled'] if self.app.busy or not self.app.path else ['!disabled'])
        self.tree.state(['disabled'] if self.app.busy else ['!disabled'])

    def changed(self, *args):
        self.report_revision = None
        self.app.error_vars['bank'].set('')
        self.app.entries['bank:limit'].state(['!invalid'])
        if self.app.playing:
            self.app.stop()
        if self.report:
            self.app.set_status('stale')
        if not args or args[0] == str(self.spacecan):
            self.refresh()
        self.app._update_buttons()
        self.app._update_report()

    def refresh(self):
        self.tree.delete(*self.tree.get_children())
        for i, path in enumerate(self.paths):
            role = f'AYM3_TRACK_{i:03d}'
            if self.spacecan.get():
                role = SPACECAN_LABELS[i] if i < len(SPACECAN_LABELS) else '—'
            self.tree.insert('', 'end', iid=str(i), values=(i + 1, path.name, role))
        if self.paths:
            self.tree.selection_set(str(self.selected))
            self.tree.focus(str(self.selected))
            self.tree.see(str(self.selected))
        self.source.configure(text=str(self.paths[self.selected]) if self.paths else self.app.tr('bank_empty'))

    def select(self, _=None):
        selection = self.tree.selection()
        if not selection or int(selection[0]) == self.selected:
            return
        if self.app.busy:
            self.tree.selection_set(str(self.selected))
            return
        if self.app.playing:
            self.app.stop()
        self.selected = int(selection[0])
        self.source.configure(text=str(self.paths[self.selected]))

    def open(self):
        paths = filedialog.askopenfilenames(parent=self.app.root,
            filetypes=[('MIDI / AYM1 / AYM2', '*.mid *.midi *.aym'), ('All files', '*.*')])
        if paths:
            self.add(paths)

    def add_current(self):
        if self.app.path:
            self.add([self.app.path])

    def add(self, paths):
        self.selected = len(self.paths)
        self.paths.extend(map(Path, paths))
        self.changed()

    def move(self, delta):
        target = self.selected + delta
        if 0 <= target < len(self.paths):
            self.paths.insert(target, self.paths.pop(self.selected))
            self.selected = target
            self.changed()

    def remove(self):
        if self.paths:
            self.paths.pop(self.selected)
            self.selected = max(0, min(self.selected, len(self.paths) - 1))
            self.changed()

    def run(self, action, render_pcm):
        app = self.app
        paths, number = tuple(self.paths), self.selected + 1
        if not paths:
            return
        profile = 'spacecan' if self.spacecan.get() else 'generic'
        if (profile == 'spacecan' and len(paths) != len(SPACECAN_LABELS)) or len(paths) > 255:
            app.error_vars['bank'].set(app.tr('bank_count'))
            return
        try:
            limit = app._number(self.limit, 'bank:limit', 'phrase_limit', integer=True, low=0, high=MAX_PHRASES)
            has_midi = any(source_magic(path) == b'MThd' for path in paths)
            cfg = app.read_settings(for_bank=True) if has_midi else None
        except OSError as exc:
            app.fail(str(exc))
            return
        except (ValueError, TypeError) as exc:
            app._show_validation(exc)
            return
        output = asm = None
        if action == 'export':
            filename = filedialog.asksaveasfilename(parent=app.root, defaultextension='.aym3',
                        initialfile='music.aym3', filetypes=[('AYM3', '*.aym3')])
            if not filename:
                return
            output = Path(filename)
            if profile == 'spacecan':
                asm = output.with_name(output.stem + '_aym3.inc')
        csv, wav, preset = app.csv_var.get(), app.wav_var.get(), app.preset_path

        def work():
            result = pack_aym3(paths, cfg, profile=profile, max_phrases=limit)
            pcm = None
            if action == 'play':
                trace = result.bank.tracks[number - 1]
                pcm = render_pcm(frames_from_stream(trace), trace.clock)
            if output:
                result.write(output, asm=asm, csv=csv, wav=wav, track=number, preset=preset)
            return result.report, pcm, output
        app._start_job(action, work)

    def summary(self):
        tr, r = self.app.tr, self.report
        lines = [f"AYM3   ·   {r['packer_version']}   ·   {r['clock_hz']:,} Hz   ·   {r['profile']}",
                 tr('bank_sizes', **r), tr('bank_breakdown', **r), tr('bank_totals', **r)]
        for i, row in enumerate(r['tracks'], 1):
            loop = row['loop_frame'] if row['loop_frame'] is not None else 'STOP'
            lines.extend(['', f"{i}. {row['name']}   ·   {row['label']}   ·   {row['source_format'].upper()}",
                          tr('bank_row', loop=loop, **row)])
            if 'midi' in row:
                lines.append(f"{tr('lost_metric')}   {row['midi']['lost_note_instances']}")
        if r['warnings']:
            lines.extend(['', tr('report_warnings'), *r['warnings']])
        return '\n'.join(lines)
