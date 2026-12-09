#!/usr/bin/env python3
"""COLDWIRE desktop access panel."""

import argparse
from concurrent.futures import Future
from datetime import datetime
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
import zlib

import coldwire_access as panel
from deploy import host_identity
from node_replacement import replace_node
from desktop_files import copy_private, issue_and_export, regular
from desktop_icons import icon, tint
from desktop_theme import DARK, LIGHT, ON_HIGHLIGHT, native_title_bar, system_dark
from desktop_tooltips import Tooltips
from exit_config import replace_private, write_private
from operator_lock import locked
import restore_backup
import update_lists


PAGES = (
    ('nodes', 'Узлы A и B'), ('users', 'Пользователи'), ('files', 'Файлы и копии'),
    ('routes', 'Маршруты'), ('log', 'Журнал'), ('settings', 'Настройки'),
)
PAGE_HINTS = {
    'nodes': 'Установка COLDWIRE, проверка A и B и подключение по SSH.',
    'users': 'Выдача и импорт профилей. Отзыв доступа для устройства или пользователя.',
    'files': 'Локальные профили, настройки и зашифрованные резервные копии.',
    'routes': 'Создание и сравнение списков адресов, которые клиент открывает напрямую.',
    'log': 'Ход и результат операций за текущий сеанс приложения.',
    'settings': 'Выбор папки оператора и расположение настроек панели.',
}
DEVICE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}')
VPN_FILES = [('Профиль VPN', '*.vpn')]
BACKUP_FILES = [('Резервная копия COLDWIRE', '*.cwbackup')]
INSTALL_STEPS = {
    'ssh': 'Проверка SSH',
    'prepare': 'Подготовка узлов',
    'exit': 'AmneziaWG на B',
    'relay': 'Реле на A',
    'access': 'Брандмауэр и SPA',
    'verify': 'Проверка SSH и VPN',
}
TCP_STATES = {
    'reachable': 'Доступен',
    'refused': 'Соединение отклонено',
    'timeout': 'Нет ответа',
    'network_error': 'Ошибка сети',
}
PORT_ERRORS = {
    'inventory': 'Не удалось прочитать список сокетов по SSH.',
    'entry_ssh': 'Не удалось подключиться к A через SPA и SSH.',
    'entry_required': 'Для просмотра сокетов B нужен доступ по SSH через A.',
    'exit_ssh': 'Не удалось подключиться к B по SSH через A.',
}
ACCESS_NODES = {'entry': 'Вход A', 'exit': 'Выход B'}
ACCESS_ROLES = {'guest': 'Без SPA', 'device': 'Клиент. SPA', 'admin': 'Админ. SPA'}


class Canceled(Exception):
    pass


class Form(simpledialog.Dialog):
    def __init__(self, parent, title, fields, hint='', *, tips, palette):
        self.fields, self.hint, self.result = fields, hint, None
        self.tips, self.palette = tips, palette
        super().__init__(parent, title)

    def body(self, frame):
        self.configure(bg=self.palette.canvas)
        frame.configure(bg=self.palette.canvas)
        self.after_idle(lambda: native_title_bar(self, self.palette is DARK))
        if self.hint:
            ttk.Label(frame, text=self.hint, wraplength=480).grid(row=0, columnspan=2, sticky='w', pady=(4, 12))
        self.entries = {}
        for row, (key, label, initial, hide, help_text) in enumerate(self.fields, 1):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky='w', padx=(4, 12), pady=4)
            entry = ttk.Entry(frame, width=35, show='•' if hide else '')
            self.tips.attach(entry, help_text)
            entry.insert(0, initial)
            entry.grid(row=row, column=1, sticky='ew', pady=4)
            self.entries[key] = entry
        return next(iter(self.entries.values()))

    def buttonbox(self):
        buttons = ttk.Frame(self, padding=(12, 4, 12, 12))
        buttons.pack(fill='x')
        cancel = ttk.Button(buttons, text='Отмена', command=self.cancel)
        self.tips.attach(cancel, 'Закрыть окно без применения введённых данных. Также работает Esc.')
        cancel.pack(side='right', padx=4)
        proceed = ttk.Button(buttons, text='Продолжить', style='Primary.TButton', command=self.ok)
        self.tips.attach(proceed, 'Принять введённые данные и перейти к следующему шагу. Также работает Enter.')
        proceed.pack(side='right')
        self.bind('<Return>', self.ok)
        self.bind('<Escape>', self.cancel)

    def apply(self):
        self.result = {key: entry.get() for key, entry in self.entries.items()}


def launch_terminal(command, *, cwd):
    if sys.platform == 'win32':
        return subprocess.call(command, cwd=cwd, creationflags=subprocess.CREATE_NEW_CONSOLE)
    if sys.platform == 'darwin':
        with tempfile.TemporaryDirectory(prefix='coldwire-terminal-') as tmp:
            script = Path(tmp) / 'COLDWIRE-SSH.command'
            script.write_text('#!/bin/sh\ncd ' + shlex.quote(str(cwd)) + ' || exit\nexec ' + shlex.join(command) + '\n')
            script.chmod(0o700)
            return subprocess.call(['open', '-n', '-W', '-a', 'Terminal', str(script)])
    for terminal, options in (('gnome-terminal', ['--wait', '--']), ('xterm', ['-e']),
                              ('x-terminal-emulator', ['-e'])):
        if shutil.which(terminal):
            return subprocess.call([terminal, *options, *command], cwd=cwd)
    raise OSError('Установите GNOME Terminal или xterm, чтобы открыть SSH.')


class Admin:
    def __init__(self, root, home, folder=None, *, allow_private=False):
        self.root, self.home = root, home
        self.allow_private = allow_private
        self.events = Queue()
        self.running, self.page = False, 'nodes'
        self.status_rows, self.records, self.manifest = {}, {}, {}
        self.files, self.log = {}, []
        self.access_view = self.access_setup = False
        self.access_mode = 'external'
        self.access_report = self.access_local = self.access_cancel = None
        self.tips = Tooltips(root)
        self.prefs_path = home / 'desktop.json'
        self.prefs = {'backup_folders': [], 'list_folders': [], 'export_files': []}
        self.folder = folder
        root.title('COLDWIRE Admin')
        width = min(1100, root.winfo_screenwidth() - 48)
        height = min(720, root.winfo_screenheight() - 96)
        root.geometry(f'{width}x{height}')
        root.minsize(min(890, width), min(600, height))
        root.protocol('WM_DELETE_WINDOW', self.close)
        self.dark = system_dark()
        self.palette = DARK if self.dark else LIGHT
        self.icons = {name: icon(root, name, 2, ink=self.palette.ink) for name, _ in PAGES}
        self.icons.update({name: icon(root, name, ink=self.palette.ink) for name in ('copy', 'restore', 'archive', 'delete')})
        self.mark = icon(root, 'app', 3, ink=self.palette.ink)
        root.iconphoto(True, self.mark)
        self.theme()
        self.notice = tk.StringVar(value='Готово')
        self.context = tk.StringVar(value='')
        self.access_stage = tk.StringVar()
        self.access_node = tk.StringVar(value='entry')
        self.access_role = tk.StringVar(value='guest')
        self.access_only_unexpected = tk.BooleanVar()
        self.access_full_tcp = tk.BooleanVar()
        self.access_inputs = {
            key: tk.StringVar(value=value) for key, value in (
                ('observer_address', ''), ('observer_user', 'root'), ('observer_fingerprint', ''),
                ('observer_key', ''), ('client_profile', ''), ('tcp_ports', ''),
            )
        }
        self.install_started = None
        self.build()
        try:
            if regular(self.prefs_path):
                settings = json.loads(self.prefs_path.read_text(encoding='utf-8'))
                for key in self.prefs:
                    if isinstance(settings.get(key), list):
                        self.prefs[key] = [value for value in settings[key] if isinstance(value, str)]
                if folder is None and isinstance(settings.get('operator'), str):
                    self.folder = Path(settings['operator'])
        except (OSError, ValueError, AttributeError) as error:
            self.record(f'Не удалось прочитать настройки: {error}')
        if self.folder is None:
            for candidate in (home / 'access-panel', panel.ROOT / 'private/coldwire-installation'):
                if regular(candidate / 'operator.json'):
                    self.folder = candidate
                    break
        self.show('nodes')
        root.after_idle(lambda: native_title_bar(root, self.dark))
        root.after(40, self.drain)
        root.after(3000, self.poll_theme)

    def theme(self):
        c = self.palette
        style = ttk.Style(self.root)
        style.theme_use('clam')
        style.configure('.', background=c.surface, foreground=c.text, font=('TkDefaultFont', 10))
        style.map('.', background=[('disabled', c.surface), ('active', c.hover)],
                  foreground=[('disabled', c.muted)])
        style.configure('TFrame', background=c.canvas)
        style.configure('Surface.TFrame', background=c.surface)
        style.configure('TLabel', background=c.canvas)
        style.configure('Brand.TLabel', background=c.surface, font=('TkFixedFont', 17, 'bold'))
        style.configure('Muted.TLabel', foreground=c.muted)
        style.configure('Surface.Muted.TLabel', background=c.surface)
        style.configure('Title.TLabel', font=('TkDefaultFont', 19, 'bold'))
        style.configure('Status.TLabel', background=c.surface, foreground=c.green)
        style.configure('Warning.TLabel', foreground=c.amber)
        style.configure('Alert.TLabel', foreground=c.red)
        style.configure('Install.Horizontal.TProgressbar', background=c.highlight, troughcolor=c.edge,
                        bordercolor=c.edge, lightcolor=c.highlight, darkcolor=c.highlight)
        style.configure('TNotebook', background=c.canvas, bordercolor=c.edge)
        style.map('TNotebook.Tab', foreground=[('selected', ON_HIGHLIGHT)],
                  background=[('selected', c.highlight), ('active', c.hover)])
        style.configure('Tooltip.TLabel', background=c.surface, bordercolor=c.blue, foreground=c.text)
        style.configure('TButton', background=c.surface, bordercolor=c.edge, lightcolor=c.edge,
                        darkcolor=c.edge, focuscolor=c.blue, focussolid=True, padding=(9, 6), anchor='center')
        style.map('TButton', background=[('pressed', c.edge), ('active', c.hover), ('disabled', c.canvas)],
                  bordercolor=[('focus', c.blue)], lightcolor=[('focus', c.blue)], darkcolor=[('focus', c.blue)],
                  foreground=[('disabled', c.muted)])
        for marked_style in ('Primary.TButton', 'Current.Nav.TButton'):
            style.configure(marked_style, background=c.highlight, foreground=ON_HIGHLIGHT,
                            focuscolor=ON_HIGHLIGHT)
            style.map(marked_style, background=[('disabled', c.canvas), ('pressed', c.highlight_hover),
                                                ('active', c.highlight_hover)])
        style.configure('Danger.TButton', foreground=c.red)
        style.configure('Nav.TButton', anchor='w', padding=(10, 9))
        style.configure('TCheckbutton', background=c.canvas, foreground=c.text, padding=(5, 4),
                        indicatorbackground=c.surface, indicatorforeground=ON_HIGHLIGHT,
                        upperbordercolor=c.edge, lowerbordercolor=c.edge,
                        indicatormargin=(1, 0, 7, 0), indicatorsize=14, focuscolor=c.blue, focussolid=True)
        style.map('TCheckbutton', background=[('disabled', c.canvas), ('pressed', c.edge), ('active', c.hover)],
                  indicatorbackground=[('disabled', c.hover), ('selected', c.highlight), ('active', c.hover)],
                  indicatorforeground=[('disabled', c.muted)], foreground=[('disabled', c.muted)])
        style.configure('TRadiobutton', background=c.canvas, foreground=c.text, padding=(5, 4),
                        indicatorbackground=c.surface, indicatorforeground=ON_HIGHLIGHT,
                        upperbordercolor=c.edge, lowerbordercolor=c.edge, focuscolor=c.blue)
        style.map('TRadiobutton', background=[('disabled', c.canvas), ('active', c.hover)],
                  indicatorbackground=[('selected', c.highlight), ('active', c.hover)])
        style.configure('TEntry', fieldbackground=c.surface, insertcolor=c.text, bordercolor=c.edge,
                        lightcolor=c.edge, selectbackground=c.highlight, selectforeground=ON_HIGHLIGHT)
        style.map('TEntry', bordercolor=[('focus', c.blue)], lightcolor=[('focus', c.blue)],
                  fieldbackground=[('disabled', c.canvas), ('readonly', c.hover)])
        style.configure('TCombobox', fieldbackground=c.surface, arrowcolor=c.text,
                        selectbackground=c.highlight, selectforeground=ON_HIGHLIGHT)
        style.map('TCombobox', fieldbackground=[('readonly', c.surface)])
        self.root.option_add('*TCombobox*Listbox.background', c.surface)
        self.root.option_add('*TCombobox*Listbox.foreground', c.text)
        self.root.option_add('*TCombobox*Listbox.selectBackground', c.highlight)
        self.root.option_add('*TCombobox*Listbox.selectForeground', ON_HIGHLIGHT)
        style.configure('Treeview', background=c.surface, fieldbackground=c.surface, bordercolor=c.edge,
                        lightcolor=c.edge, focuscolor=c.blue, focussolid=True, rowheight=32)
        style.configure('Treeview.Heading', background=c.hover, foreground=c.muted,
                        bordercolor=c.edge, lightcolor=c.edge, darkcolor=c.edge)
        style.map('Treeview', background=[('selected', c.highlight)], foreground=[('selected', ON_HIGHLIGHT)],
                  focuscolor=[('selected', ON_HIGHLIGHT)], bordercolor=[('focus', c.blue)],
                  lightcolor=[('focus', c.blue)])
        style.configure('Vertical.TScrollbar', troughcolor=c.canvas, background=c.hover, bordercolor=c.edge,
                        lightcolor=c.edge, darkcolor=c.edge, arrowcolor=c.muted, gripcount=0)
        style.map('Vertical.TScrollbar', background=[('pressed', c.highlight), ('active', c.edge)])
        self.repaint(self.root)

    def repaint(self, widget):
        c = self.palette
        if isinstance(widget, (tk.Tk, tk.Toplevel, tk.Frame, tk.Canvas)):
            widget.configure(bg=c.canvas)
            if isinstance(widget, (tk.Tk, tk.Toplevel)):
                native_title_bar(widget, self.dark)
        elif isinstance(widget, tk.Text):
            widget.configure(background=c.surface, foreground=c.text, selectbackground=c.highlight,
                             selectforeground=ON_HIGHLIGHT, highlightcolor=c.blue, highlightbackground=c.edge)
        for child in widget.winfo_children():
            self.repaint(child)

    def poll_theme(self):
        Thread(target=lambda: self.events.put(('theme', system_dark())), daemon=True).start()

    def apply_theme(self, dark):
        if dark == self.dark:
            return
        self.tips.hide()
        self.dark = dark
        self.palette = DARK if dark else LIGHT
        self.theme()
        for name, image in self.icons.items():
            ink = DARK.ink if name == self.page else self.palette.ink
            tint(image, name, 2 if name in PAGE_HINTS else 1, ink)
        tint(self.mark, 'app', 3, self.palette.ink)

    def build(self):
        header = ttk.Frame(self.root, style='Surface.TFrame', padding=(17, 10))
        header.pack(fill='x')
        ttk.Label(header, text='COLDWIRE', image=self.mark, compound='left',
                  style='Brand.TLabel').pack(side='left')
        ttk.Label(header, text='Панель управления', style='Surface.Muted.TLabel').pack(side='left', padx=16)
        body = ttk.Frame(self.root)
        body.pack(fill='both', expand=True)
        nav = ttk.Frame(body, style='Surface.TFrame', padding=(9, 15))
        nav.pack(side='left', fill='y')
        self.navigation = {}
        for name, label in PAGES:
            button = ttk.Button(nav, text='  ' + label, image=self.icons[name], compound='left',
                                style='Nav.TButton', width=19, command=lambda name=name: self.show(name))
            self.tips.attach(button, PAGE_HINTS[name])
            button.pack(fill='x', pady=2)
            self.navigation[name] = button
        self.content = ttk.Frame(body, padding=(21, 17))
        self.content.pack(side='left', fill='both', expand=True)
        self.status = ttk.Frame(self.root, style='Surface.TFrame', padding=(15, 7))
        self.status.pack(fill='x')
        notice = ttk.Label(self.status, textvariable=self.notice, style='Status.TLabel')
        self.tips.attach(notice, 'Текущая операция или результат последнего действия. Подробности есть в журнале.')
        notice.pack(side='left')
        context = ttk.Label(self.status, textvariable=self.context, style='Surface.Muted.TLabel')
        self.tips.attach(context, 'Активная папка оператора. Путь и выбор другой папки доступны в настройках.')
        context.pack(side='right')

        self.install_panel = ttk.Frame(self.root, style='Surface.TFrame', padding=(15, 7))
        header = ttk.Frame(self.install_panel, style='Surface.TFrame')
        header.pack(fill='x')
        self.install_label = ttk.Label(header, style='Status.TLabel')
        self.install_label.pack(side='left')
        self.install_dismiss = ttk.Button(header, text='Скрыть', command=self.install_panel.pack_forget)
        self.install_dismiss.pack(side='right')
        ttk.Button(header, text='Журнал', command=lambda: self.show('log')).pack(side='right', padx=6)
        bars = ttk.Frame(self.install_panel, style='Surface.TFrame')
        bars.pack(fill='x', pady=(3, 5))
        self.install_total = ttk.Progressbar(bars, maximum=len(INSTALL_STEPS), style='Install.Horizontal.TProgressbar')
        self.install_total.pack(side='left', fill='x', expand=True)
        self.install_activity = ttk.Progressbar(bars, mode='indeterminate', length=64,
                                                style='Install.Horizontal.TProgressbar')
        self.install_activity.pack(side='left', padx=(6, 0))
        steps = ttk.Frame(self.install_panel, style='Surface.TFrame')
        steps.pack(fill='x')
        self.install_steps = []
        for index, title in enumerate(INSTALL_STEPS.values()):
            label = ttk.Label(steps, text=title, style='Surface.Muted.TLabel')
            label.grid(row=index // 3, column=index % 3, sticky='w', padx=(0, 20))
            self.install_steps.append(label)

    def report_install(self, phase, detail='', *, waiting=False):
        self.events.put(('install', (phase, detail, waiting)))

    def show_install_progress(self, phase, detail, waiting):
        index = tuple(INSTALL_STEPS).index(phase)
        new_phase = self.install_started is None or self.install_index != index
        if self.install_started is None:
            self.install_panel.pack(fill='x', before=self.status)
            self.install_dismiss.state(['disabled'])
        if new_phase:
            self.install_started = time.monotonic()
        self.install_index = index
        self.install_text = f'Этап {index + 1} из {len(INSTALL_STEPS)} · {detail or INSTALL_STEPS[phase]}'
        self.install_total['value'] = index
        for step, (label, title) in enumerate(zip(self.install_steps, INSTALL_STEPS.values())):
            marker = '✓' if step < index else '•' if step == index else '○'
            label['text'] = f'{marker} {title}'
        self.install_activity.stop()
        if not waiting:
            self.install_activity.start(65)
        self.refresh_install_clock()
        self.record(self.install_text)

    def refresh_install_clock(self):
        if self.install_started is not None:
            minutes, seconds = divmod(int(time.monotonic() - self.install_started), 60)
            text = f'{self.install_text} · {minutes:02d}:{seconds:02d}'
            if self.install_label['text'] != text:
                self.install_label['text'] = text

    def finish_install_progress(self, outcome):
        if self.install_started is None:
            return
        self.install_started = None
        self.install_activity.stop()
        self.install_dismiss.state(['!disabled'])
        phase = tuple(INSTALL_STEPS.values())[self.install_index]
        if outcome == 'Готово':
            self.install_total['value'] = len(INSTALL_STEPS)
            for label, title in zip(self.install_steps, INSTALL_STEPS.values()):
                label['text'] = f'✓ {title}'
        self.install_label['text'] = f'{outcome} · {phase}'

    def record(self, message):
        self.log.append(f'{datetime.now():%H:%M:%S}  {message}')
        if self.page == 'log' and hasattr(self, 'journal') and self.journal.winfo_exists():
            self.journal.configure(state='normal')
            self.journal.insert('end', self.log[-1] + '\n')
            self.journal.see('end')
            self.journal.configure(state='disabled')

    def write_prefs(self):
        if not self.home.is_dir():
            self.home.mkdir(parents=True, mode=0o700)
            restore_backup.restrict_directory(self.home)
        settings = self.prefs | {'operator': str(self.folder) if self.folder else None}
        replace_private(self.prefs_path, json.dumps(settings, indent=2, ensure_ascii=False) + '\n')

    def reload(self):
        self.manifest, self.records = {}, {}
        if self.folder and regular(self.folder / 'operator.json'):
            try:
                manifest = json.loads((self.folder / 'operator.json').read_text(encoding='utf-8'))
                assert_operator(manifest)
                self.manifest = manifest
                records = panel.load_devices(self.folder / 'devices.json')
                if any(not DEVICE_NAME.fullmatch(name) or not DEVICE_NAME.fullmatch(record['user'])
                       for name, record in records.items()):
                    raise ValueError('Недопустимое имя в реестре устройств.')
                self.records = records
            except (OSError, ValueError, KeyError, TypeError) as error:
                self.record(f'Не удалось открыть реестр оператора: {error}')
        label = self.folder.name if self.manifest else 'Оператор не выбран'
        self.context.set(label)

    def show(self, page):
        self.tips.hide()
        self.page = page
        self.reload()
        for name, button in self.navigation.items():
            current = name == page
            button.configure(style='Current.Nav.TButton' if current else 'Nav.TButton')
            tint(self.icons[name], name, 2, DARK.ink if current else self.palette.ink)
        for child in self.content.winfo_children():
            child.destroy()
        title = 'Внешний доступ' if page == 'nodes' and self.access_view else dict(PAGES)[page]
        ttk.Label(self.content, text=title, style='Title.TLabel').pack(anchor='w', pady=(0, 10))
        getattr(self, page + '_page')()

    def button(self, row, label, command, style='TButton', picture=None, enabled=True, *, hint):
        button = ttk.Button(row, text=label, command=lambda: self.safe(command), style=style,
                            image=self.icons.get(picture, ''), compound='left')
        self.tips.attach(button, hint)
        button.pack(side='left', padx=(0, 7), pady=4)
        if not enabled:
            button.state(['disabled'])
        return button

    def row(self):
        frame = ttk.Frame(self.content)
        frame.pack(fill='x', pady=3)
        return frame

    def table(self, columns, hint, *, parent=None):
        frame = ttk.Frame(self.content if parent is None else parent)
        frame.pack(fill='both', expand=True, pady=(8, 2))
        tree = ttk.Treeview(frame, columns=tuple(k for k, _, _ in columns), show='headings', selectmode='browse')
        scrollbar = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        self.tips.attach(tree, hint)
        self.tips.attach(scrollbar, 'Прокрутите таблицу, чтобы увидеть остальные строки.')
        tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        tree.pack(side='left', fill='both', expand=True)
        for key, heading, width in columns:
            tree.heading(key, text=heading)
            tree.column(key, width=width, minwidth=60)
        return tree

    def safe(self, action):
        if self.running:
            self.notice.set('Дождитесь завершения операции')
            return
        try:
            action()
        except Canceled:
            self.notice.set('Отменено')
        except (OSError, ValueError, KeyError, TypeError, zlib.error) as error:
            self.failure(error)

    def failure(self, error):
        self.notice.set('Ошибка операции')
        self.record(str(error))
        messagebox.showerror('COLDWIRE', str(error), parent=self.root)

    def confirm(self, title, text):
        if not messagebox.askyesno(title, text, parent=self.root, default='no'):
            raise Canceled()

    def form(self, title, fields, hint=''):
        result = Form(self.root, title, fields, hint, tips=self.tips, palette=self.palette).result
        if result is None:
            raise Canceled()
        return result

    def choose(self, picker, **options):
        result = picker(parent=self.root, **options)
        if not result:
            raise Canceled()
        return Path(result).expanduser().absolute()

    def new_folder(self, title, initial):
        directory = self.choose(filedialog.askdirectory, title=title, mustexist=True)
        name = self.form(title, [('name', 'Имя новой папки', initial, False,
                                  'Имя каталога внутри выбранной папки. Укажите свободное имя без разделителей пути.')])['name'].strip()
        if not name or Path(name).name != name or name in ('.', '..') or any(c in name for c in '/\\:'):
            raise ValueError('Укажите имя папки без разделителей пути.')
        destination = directory / name
        if os.path.lexists(destination):
            raise ValueError('Выберите новое имя папки.')
        return destination

    def ask_on_main(self, action):
        result = Future()
        self.events.put(('question', (action, result)))
        return result.result()

    def prompt(self, label):
        if label.startswith('New recovery passphrase'):
            hint = 'Укажите новый пароль для переносимого ключа. Нужно не меньше 16 символов.'
        elif label.startswith('Repeat recovery passphrase'):
            hint = 'Повторите пароль, который только что задали для переносимого ключа.'
        elif label.startswith('Recovery passphrase'):
            hint = 'Введите пароль, который защищает выбранный ключ восстановления.'
        else:
            hint = 'Введите пароль sudo для указанного узла.'
        return self.ask_on_main(lambda: self.form('Пароль', [('value', label, '', True, hint)])['value'])

    def report(self, text):
        self.events.put(('log', text))

    def run(self, label, work, done=None):
        self.running = True
        self.notice.set(label + '…')
        self.record(label)
        def worker():
            try:
                result = work()
            except Exception as error:
                self.events.put(('error', error))
            else:
                self.events.put(('done', (label, done, result)))
        Thread(target=worker, daemon=True).start()

    def drain(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == 'question':
                    callback, result = value
                    try:
                        result.set_result(callback())
                    except Exception as error:
                        result.set_exception(error)
                    continue
                if kind == 'log':
                    self.record(value)
                    continue
                if kind == 'install':
                    self.show_install_progress(*value)
                    continue
                if kind == 'access_progress':
                    if self.access_cancel is not None and not self.access_cancel.is_set():
                        self.access_stage.set(value)
                    self.record(value)
                    continue
                if kind == 'access_finished':
                    self.access_cancel = None
                    self.access_stage.set('')
                    continue
                if kind == 'theme':
                    self.apply_theme(value)
                    self.root.after(3000, self.poll_theme)
                    continue
                self.running = False
                if kind == 'error':
                    if isinstance(value, Canceled):
                        self.finish_install_progress('Отменено')
                        self.notice.set('Отменено')
                    else:
                        self.finish_install_progress('Ошибка')
                        self.failure(value)
                    self.show(self.page)
                    continue
                label, done, result = value
                self.finish_install_progress('Готово')
                self.notice.set('Готово: ' + label)
                self.record('Завершено: ' + label)
                if done:
                    self.safe(lambda: done(result))
                self.show(self.page)
        except Empty:
            pass
        self.refresh_install_clock()
        self.root.after(40, self.drain)

    def close(self):
        if self.running:
            self.notice.set('Дождитесь завершения операции')
        else:
            self.root.destroy()

    def operator_args(self, **options):
        if not self.manifest:
            raise ValueError('Откройте папку оператора.')
        return argparse.Namespace(folder=self.folder, prompt=self.prompt, report=self.report, **options)

    def message(self, result):
        self.record(result)
        messagebox.showinfo('COLDWIRE', result, parent=self.root)

    def nodes_page(self):
        if not self.manifest:
            ttk.Label(self.content, text='Установите COLDWIRE на два сервера или откройте существующую папку оператора.',
                      style='Muted.TLabel', wraplength=570).pack(anchor='w', pady=(3, 12))
            actions = self.row()
            self.button(actions, 'Новая установка', self.install, 'Primary.TButton',
                        hint='Настроить новый вход A и выход B. Понадобятся данные SSH обоих серверов.')
            self.button(actions, 'Открыть папку оператора', self.open_operator,
                        hint='Открыть уже настроенную установку. Выберите папку с файлом operator.json.')
            return
        if self.access_view:
            self.access_page()
            return
        actions = self.row()
        self.button(actions, 'Проверить узлы', self.refresh_status, 'Primary.TButton',
                    hint='Обновить состояние SSH и брандмауэра на A и B.')
        self.button(actions, 'Внешний доступ…', self.open_access,
                    hint='Сравнить внешнюю доступность портов A и B при разных допусках SPA.')
        self.button(actions, 'SSH на A', lambda: self.ssh('entry'),
                    hint='Открыть терминал на входном узле A с ключом оператора.')
        self.button(actions, 'SSH на B', lambda: self.ssh('exit'),
                    hint='Открыть терминал на выходном узле B. SSH проходит через A.')
        self.button(actions, 'Сохранить отчёт', self.save_status, enabled=bool(self.status_rows),
                    hint='Сохранить результат в JSON без адресов и ключей. Сначала нажмите «Проверить узлы».')
        table = self.table((('role', 'Узел', 115), ('host', 'Адрес SSH', 160),
                            ('ssh', 'SSH', 115), ('firewall', 'Брандмауэр', 200)),
                           'Адреса управления и результаты последней проверки SSH и брандмауэра.')
        firewall = {'confirmed': 'Подтверждён', 'staged': 'Ожидает подтверждения', 'missing': 'Правила отсутствуют'}
        for entry in self.manifest['ssh']:
            role = entry['role']
            status = self.status_rows.get(role, {})
            table.insert('', 'end', values=('A · Вход' if role == 'entry' else 'B · Выход',
                                           f'{entry["host"]}:{entry["port"]}', status.get('ssh', 'Не проверен'),
                                           firewall.get(status.get('firewall'), 'Не проверен')))
        existing, native, unit, _ = panel.panel_backends(self.manifest)
        if not existing and unit != panel.PILOT_SPA:
            actions = self.row()
            self.button(actions, 'Заменить вход A…', lambda: self.replace_node('entry'),
                        hint='Настроить новый вход и сохранить обновлённые профили в отдельную папку оператора.')
            self.button(actions, 'Заменить выход B…', lambda: self.replace_node('exit'),
                        hint='Перенести AmneziaWG на новый выход, сохранив ключ сервера, пиры и адрес подключения.')
        if existing and unit == panel.PILOT_SPA:
            actions = self.row()
            self.button(actions, 'Состояние миграции B', lambda: self.migrate('status'),
                        hint='Узнать, какой сервис работает на B и ждёт ли перенос подтверждения.')
            if native is None:
                self.button(actions, 'Перенести B на systemd', lambda: self.migrate('stage'),
                            hint='Запустить перенос старой установки B на systemd с автоматическим откатом через 10 минут.')
                self.button(actions, 'Подтвердить', lambda: self.migrate('confirm'),
                            hint='Закрепить перенос после проверки SSH и уже выданного VPN-профиля.')
                self.button(actions, 'Откатить', lambda: self.migrate('rollback'), 'Danger.TButton',
                            hint='Вернуть прежнюю конфигурацию B, пока перенос ждёт подтверждения.')

    def choose_operator(self, folder):
        if not regular(folder / 'operator.json'):
            raise ValueError('В выбранной папке отсутствует operator.json.')
        assert_operator(json.loads((folder / 'operator.json').read_text(encoding='utf-8')))
        self.folder, self.status_rows = folder, {}
        self.access_view = self.access_setup = False
        self.access_report = self.access_local = None
        self.access_mode = 'external'
        self.access_inputs['client_profile'].set('')
        self.write_prefs()
        self.show('nodes')

    def open_operator(self):
        self.choose_operator(self.choose(filedialog.askdirectory, title='Папка оператора COLDWIRE'))

    def install(self):
        fields = []
        for prefix, role in (('entry', 'Вход A'), ('exit', 'Выход B')):
            fields += [(prefix, f'{role} · IPv4[:порт SSH]', '', False,
                        'IPv4 узла для установки. Если SSH слушает на другом порту, добавьте его через двоеточие.'),
                       (prefix + '_user', f'{role} · логин', 'root', False,
                        'Имя учётной записи SSH с доступом root или sudo.'),
                       (prefix + '_password', f'{role} · пароль', '', True,
                        'Пароль для этой учётной записи. Панель отправит его после подтверждения ключа SSH.')]
        values = self.form('Установка COLDWIRE', fields, 'Если порт SSH не указан, используется 22.')
        if any(not value for value in values.values()):
            raise ValueError('Заполните адрес, логин и пароль для обоих серверов.')
        folder = self.new_folder('Где сохранить папку оператора', 'coldwire-operator')
        args = argparse.Namespace(folder=folder, strict_host_keys=True, progress=self.report_install,
                                  allow_private_endpoint=self.allow_private, **values)
        def install_verified():
            for role in ('entry', 'exit'):
                node = 'A' if role == 'entry' else 'B'
                self.report_install('ssh', f'Получение SSH-ключа узла {node}')
                server = panel.read_server(role, args)
                identity = host_identity(server)
                self.report_install('ssh', f'Ожидает подтверждения SSH-ключа узла {node}', waiting=True)
                self.ask_on_main(lambda: self.confirm('Проверка ключа узла',
                    f'{server.host}:{server.port}\n\n{identity}\n\n'
                    'Сверьте отпечаток с ключом в консоли провайдера перед отправкой пароля. Совпадает?'))
                setattr(args, role + '_fingerprint', identity)
            panel.install(args)
            return folder
        self.run('Установка COLDWIRE', install_verified, self.choose_operator)

    def refresh_status(self):
        args = self.operator_args()
        self.status_rows = {}
        self.run('Проверка узлов', lambda: panel.inspect_status(args),
                 lambda rows: self.status_rows.update((row['role'], row) for row in rows))

    def open_access(self):
        self.access_view = True
        self.show('nodes')

    def access_page(self):
        actions = self.row()
        def back():
            self.access_view = self.access_setup = False
            self.show('nodes')
        self.button(actions, 'К узлам', back, hint='Вернуться к настройкам A и B.')
        if self.access_cancel is not None:
            cancel = ttk.Button(actions, text='Отменить', style='Danger.TButton', command=self.cancel_access)
            self.tips.attach(cancel, 'Остановить новые пробы и показать собранные результаты.')
            cancel.pack(side='left', pady=4)
            if self.access_cancel.is_set():
                cancel.state(['disabled'])
            ttk.Label(self.content, textvariable=self.access_stage, style='Muted.TLabel',
                      wraplength=500).pack(fill='x', pady=(8, 0))
            return
        if self.access_setup:
            self.button(actions, 'Начать проверку', self.start_access, 'Primary.TButton',
                        hint='Запустить внешние пробы для пары из текущей папки оператора.')
            self.button(actions, 'Назад', self.close_access_options, hint='Вернуться к предыдущему отчёту.')
            self.access_options()
            return
        report = self.access_report
        local = self.access_mode == 'local'
        if local and report:
            self.button(actions, 'Снаружи', lambda: self.show_access_report('external'), 'Primary.TButton',
                        hint='Показать последний отчёт с независимой внешней точки.')
        else:
            self.button(actions, 'Снаружи…', self.configure_access, 'Primary.TButton',
                        hint='Проверить A и B с независимого Linux-узла до и после допуска SPA.')
        if not local and self.access_local:
            self.button(actions, 'Локально', lambda: self.show_access_report('local'),
                        hint='Показать последний отчёт с этого компьютера.')
        else:
            self.button(actions, 'Повторить…' if local else 'Локально…', self.check_ports,
                        hint='Проверить выбранные TCP-порты с этого компьютера и прочитать сокеты узлов.')
        if report is None and self.access_local is None:
            ttk.Label(self.content, text='Чтобы проверить доступ извне, укажите независимый Linux-узел '
                      'и отдельный тестовый профиль COLDWIRE.', style='Muted.TLabel',
                      wraplength=500).pack(anchor='w', pady=(8, 0))
            return
        if local:
            summary, style = 'Проверка с этого компьютера', 'TLabel'
            self.access_report_context = 'На доступ может влиять действующий допуск SPA.'
        else:
            unexpected = len(report['unexpected'])
            if unexpected:
                summary, style = f'Неожиданный доступ · {unexpected}', 'Alert.TLabel'
                if report['partial']:
                    summary += ' · проверка неполная'
            elif report['partial'] or not any(node['rows'] for node in report['nodes'].values()):
                summary, style = 'Проверка неполная', 'Warning.TLabel'
            else:
                summary, style = 'В проверенной выборке всё ожидаемо', 'TLabel'
            self.access_report_context = ' · '.join(part for part in (report.get('source'), report.get('checked')) if part)
        ttk.Label(self.content, text=summary, style=style).pack(anchor='w', pady=(2, 0))
        nodes = self.row()
        for value, name in ACCESS_NODES.items():
            selector = ttk.Radiobutton(nodes, text=name[-1], value=value, variable=self.access_node,
                                       command=self.draw_access_rows)
            self.tips.attach(selector, name)
            selector.pack(side='left')
        if not local:
            modes = tuple(ACCESS_ROLES)
            roles = ttk.Combobox(nodes, state='readonly', values=tuple(ACCESS_ROLES.values()), width=12)
            roles.current(modes.index(self.access_role.get()))
            self.tips.attach(roles, 'Без допуска, клиентский SPA или административный SPA.')
            def choose_role(_):
                self.access_role.set(modes[roles.current()])
                self.draw_access_rows()
            roles.bind('<<ComboboxSelected>>', choose_role)
            roles.pack(side='left', padx=4)
            filtered = ttk.Checkbutton(nodes, text='Отклонения', variable=self.access_only_unexpected,
                                       command=self.draw_access_rows)
            self.tips.attach(filtered, 'Показать порты с отклонением хотя бы в одном режиме допуска.')
            filtered.pack(side='left')
        self.access_caption = ttk.Label(self.content, style='Muted.TLabel')
        self.access_caption.pack(fill='x')
        self.access_caption.bind('<Configure>', lambda event: event.widget.configure(wraplength=event.width))
        detail = ttk.Frame(self.content)
        detail.pack(side='bottom', fill='x', pady=(5, 0))
        self.access_details = tk.Text(detail, height=2, width=1, wrap='word', borderwidth=0, padx=6, pady=4)
        scrollbar = ttk.Scrollbar(detail, command=self.access_details.yview)
        self.access_details.configure(yscrollcommand=scrollbar.set)
        self.access_details.pack(side='left', fill='both', expand=True)
        scrollbar.pack(side='right', fill='y')
        self.repaint(self.access_details)
        self.access_table = self.table(
            (('port', 'Порт', 92), ('service', 'Служба', 145), ('state', 'Доступ', 195)),
            'Выберите строку, чтобы увидеть подробности.')
        self.access_table.configure(height=2)
        self.access_table.bind('<<TreeviewSelect>>', lambda _: self.show_access_details())
        self.draw_access_rows()

    def configure_access(self):
        self.access_setup = True
        self.show('nodes')

    def show_access_report(self, mode):
        self.access_mode = mode
        self.show('nodes')

    def access_options(self):
        body = ttk.Frame(self.content)
        body.pack(fill='both', expand=True, pady=(5, 0))
        canvas = tk.Canvas(body, borderwidth=0, highlightthickness=0, background=self.palette.canvas)
        scrollbar = ttk.Scrollbar(body, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        fields = ttk.Frame(canvas, padding=(0, 0, 8, 0))
        area = canvas.create_window((0, 0), window=fields, anchor='nw')
        hint = ttk.Label(fields, text='Выберите доверенный независимый Linux-узел и заранее выпущенный '
                         'тестовый профиль. Узел временно получит закрытый ключ AmneziaWG этого устройства.',
                         style='Muted.TLabel')
        hint.grid(row=0, columnspan=3, sticky='w', pady=(3, 5))
        fields.bind('<Configure>', lambda _: canvas.configure(scrollregion=canvas.bbox(area)))

        def resize(event):
            canvas.itemconfigure(area, width=event.width)
            hint.configure(wraplength=max(1, min(500, event.width - 8)))

        def wheel(event):
            up = event.num == 4 or event.delta > 0
            canvas.yview_scroll(-1 if up else 1, 'units')
            return 'break'

        def focus(event):
            widget = event.widget
            top = widget.winfo_rooty() - canvas.winfo_rooty()
            if top < 0 or top + widget.winfo_height() > canvas.winfo_height():
                position = widget.winfo_rooty() - fields.winfo_rooty()
                canvas.yview_moveto(position / max(1, fields.winfo_height()))

        canvas.bind('<Configure>', resize)
        fields.columnconfigure(1, weight=1)
        for index, (key, label, tip) in enumerate((
            ('observer_address', 'Внешний узел', 'IPv4[:порт SSH] независимого Linux-узла.'),
            ('observer_user', 'Логин SSH', 'Учётная запись SSH на внешнем узле.'),
            ('observer_fingerprint', 'Отпечаток SSH', 'Укажите точный SHA256 отпечаток ключа внешнего узла.'),
            ('observer_key', 'Ключ SSH', 'Локальный закрытый SSH-ключ для внешнего узла.'),
            ('client_profile', 'Тестовый профиль', 'Выберите отдельный выданный профиль COLDWIRE (.vpn).'),
            ('tcp_ports', 'Другие TCP-порты', 'Через пробел или запятую. SSH-порты проверяются автоматически.'),
        ), start=1):
            ttk.Label(fields, text=label).grid(row=index, column=0, sticky='w', pady=3, padx=(0, 9))
            entry = ttk.Entry(fields, width=25, textvariable=self.access_inputs[key])
            self.tips.attach(entry, tip)
            entry.grid(row=index, column=1, sticky='ew', pady=3)
            if key in ('observer_key', 'client_profile'):
                def pick(name=key, title=label):
                    options = {'filetypes': VPN_FILES} if name == 'client_profile' else {}
                    path = self.choose(filedialog.askopenfilename, title=title, **options)
                    self.access_inputs[name].set(str(path))
                button = ttk.Button(fields, text='Выбрать…', command=lambda action=pick: self.safe(action))
                self.tips.attach(button, tip)
                button.grid(row=index, column=2, padx=(6, 0))
        full = ttk.Checkbutton(fields, text='Все TCP-порты без SPA', variable=self.access_full_tcp)
        self.tips.attach(full, 'Проверка всех TCP-портов управляемых A и B с внешнего узла занимает больше времени.')
        full.grid(columnspan=3, sticky='w', pady=(7, 0))
        for widget in (canvas, fields, *fields.winfo_children()):
            for event in ('<MouseWheel>', '<Button-4>', '<Button-5>'):
                widget.bind(event, wheel, add='+')
            if isinstance(widget, (ttk.Entry, ttk.Button, ttk.Checkbutton)):
                widget.bind('<FocusIn>', focus, add='+')

    def close_access_options(self):
        self.access_setup = False
        self.show('nodes')

    def start_access(self):
        options = {key: value.get().strip() for key, value in self.access_inputs.items()}
        if any(not value for key, value in options.items() if key != 'tcp_ports'):
            raise ValueError('Укажите SSH-доступ к внешнему узлу и тестовый профиль.')
        for key in ('observer_key', 'client_profile'):
            path = Path(options[key]).expanduser().absolute()
            if not regular(path):
                raise ValueError('Выберите существующие локальные файлы ключа и тестового профиля.')
            options[key] = path
        panel.diagnostic_ports(options['tcp_ports'])
        cancel = Event()
        options.update(full_tcp=self.access_full_tcp.get(), cancel=cancel, allow_private_endpoint=self.allow_private,
                       progress=lambda message: self.events.put(('access_progress', message)))
        args = self.operator_args(**options)
        self.access_cancel, self.access_setup = cancel, False
        self.access_stage.set('Подготовка внешней проверки…')

        def scan():
            try:
                from external_access import inspect_external
                return inspect_external(args)
            finally:
                self.events.put(('access_finished', None))

        def ready(report):
            self.access_report, self.access_mode = report, 'external'

        self.run('Внешняя проверка портов', scan, ready)
        self.show('nodes')

    def cancel_access(self):
        cancel = self.access_cancel
        if cancel is not None and not cancel.is_set():
            cancel.set()
            self.access_stage.set('Завершение проверки…')
            self.show('nodes')

    def check_ports(self):
        values = self.form('Локальная проверка', [
            ('tcp_ports', 'Дополнительные TCP-порты', '', False,
             'Введите до 16 номеров через пробел или запятую. SSH-порты A и B проверяются автоматически.'),
        ], 'Панель прочитает сокеты A и B по SSH и проверит TCP с этого компьютера.')
        panel.diagnostic_ports(values['tcp_ports'])

        def relay_password():
            try:
                return self.prompt('entry sudo password: ')
            except Canceled:
                return None

        args = self.operator_args(tcp_ports=values['tcp_ports'], relay_password=relay_password)
        def ready(results):
            self.access_local, self.access_mode = results, 'local'

        self.run('Локальная проверка портов', lambda: panel.inspect_ports(args), ready)

    def draw_access_rows(self):
        node = self.access_node.get()
        role = self.access_role.get()
        tree = self.access_table
        tree.delete(*tree.get_children())
        self.access_row_details = {}
        if self.access_mode == 'local':
            result = self.access_local[node]
            caption = [result['host']]
            details = [PORT_ERRORS[result['error']]] if result['error'] else []
            if node == 'entry' and result['forwards'] is None:
                details.append('Активный UDP-проброс не удалось прочитать.')
            details.append('TCP проверен с этого компьютера. Для UDP показаны сокеты и пробросы.')
            rows = list(result['sockets'] or ())
            for port, address, destination in result.get('forwards') or ():
                rows.append(('udp', port, f'Проброс к {address}:{destination}'))
            listening_tcp = {port for proto, port, _ in rows if proto == 'tcp'}
            rows.extend(('tcp', port, '') for port in result['tcp'] if port not in listening_tcp)
            for protocol, port, address in sorted(rows):
                state = result['tcp'].get(port) if protocol == 'tcp' else None
                item = tree.insert('', 'end', values=(f'{protocol.upper()} {port}', address, TCP_STATES.get(state, '')))
                self.access_row_details[item] = address
        else:
            report = self.access_report
            result = report['nodes'].get(node, {})
            caption = [report['ipv6'].get(node)]
            counts = report.get('coverage', {}).get(node, {})
            if role in counts:
                caption.insert(0, f'TCP · {counts[role]}')
            details = report['unexpected'] + report['partial']
            if result.get('host'):
                details = [result['host'], *details]
            only_unexpected = self.access_only_unexpected.get()
            for row in result.get('rows', ()):
                if only_unexpected and not row['unexpected']:
                    continue
                item = tree.insert('', 'end', values=(row['port'], row['service'], row[role]))
                self.access_row_details[item] = row['details']
        self.access_caption.configure(text=' · '.join(value for value in caption if value))
        self.access_notes = '\n'.join(filter(None, (*details, self.access_report_context)))
        if not self.access_notes:
            self.access_notes = 'Выберите порт, чтобы увидеть подробности.'
        if not tree.get_children():
            tree.insert('', 'end', values=('', '', 'Нет строк для выбранного фильтра'))
        self.show_access_details()

    def show_access_details(self):
        selected = self.access_table.selection()
        text = self.access_row_details.get(selected[0]) if selected else None
        self.access_details.configure(state='normal')
        self.access_details.delete('1.0', 'end')
        self.access_details.insert('1.0', text or self.access_notes)
        self.access_details.configure(state='disabled')

    def replace_node(self, role):
        entry = role == 'entry'
        title = 'Замена входа A' if entry else 'Замена выхода B'
        values = self.form(title, [
            (role, 'Новый IPv4[:порт SSH]', '', False, 'Адрес чистого сервера. Порт SSH по умолчанию — 22.'),
            (role + '_user', 'Логин SSH', 'root', False, 'Пользователь root или учётная запись с sudo.'),
            (role + '_password', 'Пароль SSH', '', True, 'Пароль уйдёт только после проверки ключа SSH.'),
        ], 'После замены A понадобится импортировать обновлённые профили.' if entry else
           'При смене B VPN может прерваться. Если трафик не восстановится, переподключитесь с тем же профилем.')
        if any(not value for value in values.values()):
            raise ValueError('Заполните IP, логин и пароль.')
        output = self.new_folder('Где сохранить новую папку оператора', 'coldwire-operator-' + ('a' if entry else 'b'))
        self.confirm(title, 'Подготовить новый сервер и переключить на него пару после проверки SSH и VPN?')

        def verify(server):
            self.ask_on_main(lambda: self.confirm('Проверка ключа узла',
                f'{server.host}:{server.port}\n\n{server.fingerprint}\n\n'
                'Совпадает с отпечатком в консоли провайдера?'))
            return True

        args = self.operator_args(node=role, to=output, identity=verify,
                                  allow_private_endpoint=self.allow_private, **values)
        self.run(title, lambda: replace_node(args), self.choose_operator)

    def save_status(self):
        output = self.choose(filedialog.asksaveasfilename, title='Сохранить отчёт без адресов и ключей',
                             initialfile='coldwire-status.json', defaultextension='.json')
        panel.write_status(output, list(self.status_rows.values()))
        self.notice.set('Отчёт сохранён')

    def ssh(self, role):
        args = self.operator_args(node=role, remote_command=[])
        def login():
            if panel.ssh(args, invoke=launch_terminal):
                raise OSError('Терминал SSH завершился с ошибкой. Проверьте сообщение в окне SSH.')
        self.run('Сеанс SSH ' + ('A' if role == 'entry' else 'B'), login)

    def migrate(self, action):
        prompts = {
            'stage': 'Перенести AmneziaWG на systemd? Без подтверждения B вернётся к исходной настройке через 10 минут.',
            'confirm': 'SSH и ранее выданный профиль проверены после переноса B?',
            'rollback': 'Восстановить прежнюю конфигурацию B сейчас?',
        }
        if action in prompts:
            self.confirm('Миграция B', prompts[action])
        args = self.operator_args(action=action, timeout=600)
        self.run('Миграция B', lambda: panel.migrate_exit(args))

    def users_page(self):
        actions = self.row()
        active = bool(self.manifest)
        self.button(actions, 'Добавить устройство', self.add_device, 'Primary.TButton', enabled=active,
                    hint='Создать ключ и профиль нового устройства. Сначала панель спросит, куда сохранить .vpn.')
        self.button(actions, 'Импорт .vpn', self.import_device, enabled=active,
                    hint='Добавить в панель существующий пир на B и сохранить профиль COLDWIRE.')
        actions = self.row()
        self.button(actions, 'Отозвать устройство', lambda: self.revoke(False), 'Danger.TButton', enabled=active,
                    hint='Закрыть VPN-доступ для устройства из выбранной строки.')
        self.button(actions, 'Отозвать всё у пользователя', lambda: self.revoke(True), 'Danger.TButton', enabled=active,
                    hint='Закрыть VPN-доступ для всех устройств пользователя из выбранной строки.')
        self.users = self.table((('user', 'Пользователь', 190), ('device', 'Устройство', 185), ('file', 'Локальный профиль', 250)),
                                'Выберите строку устройства мышью или стрелками, чтобы указать, чей доступ отозвать.')
        for device, record in sorted(self.records.items(), key=lambda item: (item[1]['user'], item[0])):
            profiles = (device + '.vpn', device + '-coldwire.vpn')
            profile = next((name for name in profiles if regular(self.folder / name)), 'Файл отсутствует')
            self.users.insert('', 'end', iid=device, values=(record['user'], device, profile))

    def device_fields(self):
        fields = [('user', 'Пользователь', '', False, 'Имя владельца. Под одним именем можно зарегистрировать несколько устройств.'),
                  ('name', 'Устройство', '', False, 'Уникальное имя устройства. Оно используется и в имени профиля .vpn.')]
        result = self.form('Пользователь и устройство', fields, 'Используйте 1–48 латинских букв, цифр, дефисов или подчёркиваний. Первым символом должна быть буква или цифра.')
        result = {key: value.strip() for key, value in result.items()}
        if not all(DEVICE_NAME.fullmatch(value) for value in result.values()):
            raise ValueError('Проверьте имя пользователя и устройства.')
        return result

    def destination(self, name):
        destination = self.choose(filedialog.asksaveasfilename, title='Куда сохранить профиль',
                                  initialfile=name + '.vpn', defaultextension='.vpn', filetypes=VPN_FILES)
        if os.path.lexists(destination):
            raise ValueError('Файл уже существует. Выберите другое имя.')
        if destination.suffix.lower() != '.vpn':
            raise ValueError('Профиль должен иметь расширение .vpn.')
        return destination

    def add_device(self):
        values = self.device_fields()
        destination = self.destination(values['name'])
        args = self.operator_args(action='add', **values)
        stored = args.folder / (args.name + '.vpn')
        self.run('Создание устройства', lambda: issue_and_export(lambda: panel.manage(args), stored, destination),
                 self.profile_ready)

    def import_device(self):
        values = self.device_fields()
        source = self.choose(filedialog.askopenfilename, title='Исходный профиль AmneziaVPN', filetypes=VPN_FILES)
        original = panel.decode(source.read_bytes())
        needs_donor = (not panel.awg_section(original).get('last_config')
                       and bool({'userName', 'password', 'sshKey'} & original.keys()))
        donor = self.choose(filedialog.askopenfilename, title='Соответствующий клиентский профиль', filetypes=VPN_FILES) if needs_donor else None
        destination = self.destination(values['name'] + '-coldwire')
        args = self.operator_args(source=source, client_profile=donor, output=None, **values)
        stored = args.folder / (args.name + '-coldwire.vpn')
        def enroll():
            if os.path.lexists(stored):
                raise ValueError('Локальный профиль уже существует. Выберите его в «Файлы и копии».')
            return issue_and_export(lambda: panel.import_profile(args), stored, destination)
        self.run('Импорт профиля', enroll, self.profile_ready)

    def profile_ready(self, result):
        destination, message = result
        if destination is not None and regular(destination):
            self.remember('export_files', destination)
        self.message(message)

    def revoke(self, all_devices):
        selected = self.users.selection()
        if not selected:
            raise ValueError('Выберите устройство в таблице.')
        name = self.records[selected[0]]['user'] if all_devices else selected[0]
        subject = f'все устройства пользователя {name}' if all_devices else f'устройство {name}'
        self.confirm('Отзыв доступа', f'Отозвать {subject}? Ранее выданные профили перестанут подключаться.')
        args = self.operator_args(action='revoke-user' if all_devices else 'revoke', name=name, user=None)
        self.run('Отзыв доступа', lambda: panel.manage(args))

    def files_page(self):
        actions = self.row()
        self.button(actions, 'Создать копию A и B', self.backup, 'Primary.TButton', 'archive', bool(self.manifest),
                    hint='Сохранить зашифрованную копию обоих узлов и папки оператора. Понадобится доступ к A и B.')
        self.button(actions, 'Открыть архив…', self.open_backup, picture='restore',
                    hint='Выбрать файл .cwbackup, чтобы проверить его, восстановить папку оператора или извлечь файлы узлов.')
        self.button(actions, 'Добавить папку копий', self.add_backup_folder,
                    hint='Показать в таблице архивы .cwbackup из ещё одной локальной папки.')
        actions = self.row()
        self.button(actions, 'Копировать в…', self.copy_file, picture='copy',
                    hint='Скопировать выделенный файл в другую папку. Если имя занято, панель оставит прежний файл.')
        self.button(actions, 'Удалить локально', self.delete_file, 'Danger.TButton', 'delete',
                    hint='Удалить выбранный файл с компьютера. Чтобы отозвать VPN-доступ, откройте «Пользователи».')
        self.button(actions, 'Проверить или восстановить', self.backup_selected, picture='restore',
                    hint='Открыть действия для выбранного файла .cwbackup. Для восстановления нужен подходящий ключ.')
        self.file_table = self.table((('kind', 'Тип', 150), ('name', 'Файл', 240), ('folder', 'Папка', 340)),
                                     'Выберите файл мышью или стрелками. В последнем столбце указана его папка.')
        self.files = {}
        def add(kind, path):
            if regular(path) and path not in self.files.values():
                iid = str(len(self.files))
                self.files[iid] = path
                self.file_table.insert('', 'end', iid=iid, values=(kind, path.name, str(path.parent)))
        add('Настройки панели', self.prefs_path)
        if self.folder and self.manifest:
            for name in ('operator.json', 'devices.json', 'known_hosts'):
                add('Настройки оператора', self.folder / name)
            for path in sorted(self.folder.glob('*.vpn')):
                add('Профиль VPN', path)
        for directory in [self.home / 'backups', *map(Path, self.prefs['backup_folders'])]:
            for path in sorted(directory.glob('*.cwbackup'), reverse=True):
                add('Резервная копия', path)
        for path in sorted((self.home / 'backup-keys').glob('*.key.*'), reverse=True):
            if path.name.endswith(('.cwkey', '.dpapi')):
                add('Ключ восстановления', path)
        for directory in map(Path, self.prefs['list_folders']):
            for name in update_lists.LIST_NAMES:
                add('Список исключений', directory / (name + '.amnezia.json'))
        for path in map(Path, self.prefs['export_files']):
            if path.suffix.lower() == '.vpn':
                add('Профиль VPN', path)

    def add_backup_folder(self):
        directory = self.choose(filedialog.askdirectory, title='Папка резервных копий')
        self.remember('backup_folders', directory)
        self.show('files')

    def remember(self, key, path):
        if str(path) not in self.prefs[key]:
            self.prefs[key].append(str(path))
            self.write_prefs()

    def selected_file(self):
        selection = self.file_table.selection()
        if not selection or not regular(self.files[selection[0]]):
            raise ValueError('Выберите файл в таблице.')
        return self.files[selection[0]]

    def copy_file(self):
        source = self.selected_file()
        directory = self.choose(filedialog.askdirectory, title='Папка для копирования')
        self.run('Копирование файла', lambda: copy_private(source, directory / source.name))

    def delete_file(self):
        path = self.selected_file()
        text = f'Удалить {path.name} с этого компьютера? Это действие нельзя отменить.'
        if path.name.endswith(('.cwkey', '.dpapi')):
            text += '\nКопия может стать недоступна без другого ключа восстановления.'
        if path.name in ('devices.json', 'known_hosts'):
            text += '\nДоступ на серверах сохранится, но панель потеряет часть сведений об установке.'
        self.confirm('Удаление файла', text)
        if self.folder and path.parent == self.folder:
            with locked(self.folder):
                path.unlink()
                if path.name == 'operator.json':
                    self.folder, self.status_rows = None, {}
                    self.write_prefs()
        else:
            path.unlink()
            if path == self.prefs_path:
                self.prefs = {key: [] for key in self.prefs}
                self.folder, self.status_rows = None, {}
            elif str(path) in self.prefs['export_files']:
                self.prefs['export_files'].remove(str(path))
                self.write_prefs()
        self.show('files')

    def backup(self):
        directory = self.choose(filedialog.askdirectory, title='Куда сохранить зашифрованную копию A, B и папки оператора')
        portable = os.name != 'nt' or messagebox.askyesno('Ключ восстановления',
            'Защитить ключ паролем, чтобы использовать его на другом компьютере?\n'
            'При выборе «Нет» Windows привяжет ключ к вашей учётной записи.', default='yes', parent=self.root)
        args = self.operator_args(to=directory, portable_key=portable)
        def saved(paths):
            archive, key = paths
            self.remember('backup_folders', archive.parent)
            self.message(f'Копия: {archive}\nКлюч: {key}\nХраните их отдельно.')
        self.run('Создание резервной копии', lambda: panel.backup_workspace(args), saved)

    def backup_selected(self):
        path = self.selected_file()
        if path.suffix != '.cwbackup':
            raise ValueError('Выберите файл .cwbackup.')
        self.restore_dialog(path)

    def open_backup(self):
        self.restore_dialog(self.choose(filedialog.askopenfilename, title='Архив COLDWIRE', filetypes=BACKUP_FILES))

    def restore_dialog(self, archive):
        window = tk.Toplevel(self.root, bg=self.palette.canvas)
        window.title('Резервная копия COLDWIRE')
        window.transient(self.root)
        window.grab_set()
        window.after_idle(lambda: native_title_bar(window, self.dark))
        ttk.Label(window, text=archive.name, padding=12).pack(anchor='w')
        actions = ttk.Frame(window, padding=12)
        actions.pack(fill='x')
        for label, action, hint in (
            ('Проверить', 'check', 'Открыть архив ключом восстановления и проверить его целостность.'),
            ('Восстановить оператора', 'operator', 'Распаковать ключи и настройки оператора в новую папку.'),
            ('Извлечь файлы A и B', 'export-nodes', 'Сохранить архивы узлов для восстановления серверов из rescue-режима.'),
            ('Сохранить переносимый ключ', 'portable-key', 'Сохранить копию ключа с паролем для восстановления на другом компьютере.'),
        ):
            def choose(action=action):
                window.destroy()
                self.restore(archive, action)
            self.button(actions, label, choose, hint=hint)
        window.bind('<Escape>', lambda _: window.destroy())

    def restore(self, archive, action):
        path = restore_backup.recovery_key_path(archive)
        key = None
        if not regular(path) or not messagebox.askyesno('Ключ восстановления',
                'Использовать локальный ключ, соответствующий архиву?', parent=self.root):
            key = self.choose(filedialog.askopenfilename, title='Ключ восстановления',
                              filetypes=[('Ключ COLDWIRE', '*.cwkey *.dpapi'), ('Все файлы', '*')])
        destination = None
        if action == 'portable-key':
            destination = self.choose(filedialog.asksaveasfilename, title='Сохранить ключ',
                                      initialfile=archive.stem + '.cwkey', defaultextension='.cwkey')
        elif action != 'check':
            destination = self.new_folder('Куда восстановить файлы', archive.stem + '-' + action)
        args = argparse.Namespace(action=action, backup=archive, key=key, to=destination)
        def recovered(result):
            self.message('Архив проверен.' if destination is None else f'Файлы сохранены: {destination}')
            if action == 'operator' and messagebox.askyesno('Папка оператора', 'Открыть восстановленную папку?',
                                                           parent=self.root):
                self.choose_operator(destination)
        self.run('Восстановление из копии', lambda: restore_backup.recover(args, prompt=self.prompt, report=self.report),
                 recovered)

    def routes_page(self):
        ttk.Label(self.content, text='Создайте ru-direct и ru-services для импорта в клиент. Готовые списки появятся в «Файлы и копии».',
                  wraplength=625, style='Muted.TLabel').pack(anchor='w', pady=(0, 12))
        self.offline = tk.BooleanVar(value=False)
        self.protect_nodes = tk.BooleanVar(value=bool(self.manifest))
        offline = ttk.Checkbutton(self.content, text='Использовать встроенный снимок', variable=self.offline)
        self.tips.attach(offline, 'Взять адреса из снимка в комплекте приложения. При выключенном флажке панель запрашивает актуальные данные.')
        offline.pack(anchor='w')
        if self.manifest:
            protect = ttk.Checkbutton(self.content, text='Оставить адреса A и B в VPN', variable=self.protect_nodes)
            self.tips.attach(protect, 'Защитить IP узлов из папки оператора от попадания в списки прямого доступа.')
            protect.pack(anchor='w')
        self.compare = None
        self.compare_text = tk.StringVar(value='Сравнение с прежними списками отключено')
        actions = self.row()
        self.button(actions, 'Выбрать прежние списки', self.compare_folder,
                    hint='Указать папку с предыдущими ru-direct и ru-services. Разницу по IPv4-префиксам покажет журнал.')
        self.button(actions, 'Сбросить сравнение', self.clear_compare,
                    hint='Снять выбор предыдущей папки. Следующая генерация пройдёт без сравнения списков.')
        ttk.Label(self.content, textvariable=self.compare_text, style='Muted.TLabel').pack(anchor='w')
        self.button(self.row(), 'Сформировать оба списка', self.routes, 'Primary.TButton',
                    hint='Создать ru-direct и ru-services в новой подпапке. Готовые JSON можно импортировать в VPN-клиент.')

    def compare_folder(self):
        self.compare = self.choose(filedialog.askdirectory, title='Папка с двумя предыдущими JSON')
        self.compare_text.set(str(self.compare))

    def clear_compare(self):
        self.compare = None
        self.compare_text.set('Сравнение с прежними списками отключено')

    def routes(self):
        directory = self.choose(filedialog.askdirectory, title='Где создать папку с новыми списками')
        output = directory / datetime.now().strftime('ru-lists-%Y%m%d-%H%M%S-%f')
        hosts = [node['host'] for node in self.manifest['ssh']] if self.protect_nodes.get() else [None, None]
        args = argparse.Namespace(output=output, offline=self.offline.get(), compare_with=self.compare,
                                  entry=hosts[0], exit=hosts[1], vpn_only=[], report=self.report)
        def build():
            code = update_lists.generate(args)
            if code == update_lists.ONLINE_SOURCE_FAILED:
                self.ask_on_main(lambda: self.confirm('Источники недоступны',
                                                      'Сформировать списки из встроенного снимка?'))
                args.offline = True
                code = update_lists.generate(args)
            if code:
                raise ValueError('Не удалось создать списки. Подробности в журнале.')
            return output
        def ready(path):
            self.remember('list_folders', path)
            self.message(f'Списки сохранены: {path}')
        self.run('Генерация списков исключений', build, ready)

    def log_page(self):
        frame = ttk.Frame(self.content)
        frame.pack(fill='both', expand=True)
        self.journal = tk.Text(frame, borderwidth=0, wrap='word', padx=10, pady=10)
        self.repaint(self.journal)
        scrollbar = ttk.Scrollbar(frame, command=self.journal.yview)
        self.tips.attach(self.journal, 'Выделите нужные строки, чтобы скопировать их в буфер обмена.')
        self.tips.attach(scrollbar, 'Прокрутите журнал к сообщениям предыдущих операций.')
        scrollbar.pack(side='right', fill='y')
        self.journal.configure(yscrollcommand=scrollbar.set)
        self.journal.pack(side='left', fill='both', expand=True)
        self.journal.insert('end', '\n'.join(self.log) + '\n')
        self.journal.see('end')
        self.journal.configure(state='disabled')

    def settings_page(self):
        ttk.Label(self.content, text='Папка оператора', style='Muted.TLabel').pack(anchor='w')
        ttk.Label(self.content, text=str(self.folder) if self.folder else 'Не выбрана', wraplength=600).pack(anchor='w')
        actions = self.row()
        self.button(actions, 'Открыть другую папку', self.open_operator,
                    hint='Переключить панель на другую папку оператора с файлом operator.json.')
        self.button(actions, 'Новая установка', self.install,
                    hint='Начать установку COLDWIRE для новой пары серверов и создать отдельную папку оператора.')
        ttk.Label(self.content, text='Настройки приложения', style='Muted.TLabel').pack(anchor='w', pady=(12, 0))
        ttk.Label(self.content, text=str(self.prefs_path), wraplength=600).pack(anchor='w')


def assert_operator(manifest):
    panel.assert_operator(manifest)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--folder', type=Path)
    parser.add_argument('--allow-private-endpoint', action='store_true', help='Allow local VM/LAN addresses for setup')
    parser.add_argument('--smoke-file', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    started = time.monotonic()
    root = tk.Tk()
    if args.smoke_file:
        with tempfile.TemporaryDirectory(prefix='coldwire-gui-test-') as tmp:
            home = Path(tmp)
            operator = home / 'operator'
            operator.mkdir()
            nodes = [{'role': role, 'host': address, 'port': 22, 'user': 'root'}
                     for role, address in (('entry', '192.0.2.1'), ('exit', '192.0.2.2'))]
            write_private(operator / 'operator.json', json.dumps({'ssh': nodes}))
            write_private(operator / 'devices.json', json.dumps({'phone': {'user': 'guest'}}))
            write_private(operator / 'phone.vpn', 'test fixture')
            app = Admin(root, home, operator)
            style = ttk.Style(root)
            for dark, palette in ((True, DARK), (False, LIGHT)):
                app.apply_theme(dark)
                if style.lookup('TCheckbutton', 'background', ('active',)) != palette.hover:
                    raise ValueError('Checkbox hover does not match the panel theme')
                for page, _ in PAGES:
                    app.show(page)
                    root.update()
                    if page == 'users' and app.users.get_children() != ('phone',):
                        raise ValueError('The desktop panel could not open the fixture device')
                    if page == 'files' and operator / 'phone.vpn' not in app.files.values():
                        raise ValueError('The desktop panel could not see the fixture profile')
            app.show('routes')
            app.offline.set(True)
            app.apply_theme(True)
            if not app.offline.get():
                raise ValueError('Switching themes reset the route options')
            rendered = round(time.monotonic() - started, 3)
            backup = home / 'copy'
            backup.mkdir()
            copy_private(operator / 'phone.vpn', backup / 'phone.vpn')
            output = home / 'lists'
            messages = []
            options = argparse.Namespace(output=output, offline=True, compare_with=None,
                                         entry=None, exit=None, vpn_only=[], report=messages.append)
            if update_lists.generate(options):
                raise ValueError('The bundled route data did not generate both lists\n' + '\n'.join(messages))
            lists = sorted(path.name for path in output.glob('*.json'))
            if lists != sorted(name + '.amnezia.json' for name in update_lists.LIST_NAMES):
                raise ValueError('The desktop package did not generate both lists')
            args.smoke_file.write_text(json.dumps({'pages': len(PAGES), 'themes': ['dark', 'light'], 'tk': tk.TkVersion,
                                                  'seconds': rendered, 'lists': lists}))
            root.destroy()
        return 0
    app = Admin(root, restore_backup.data_home(), args.folder, allow_private=args.allow_private_endpoint)
    root.mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
