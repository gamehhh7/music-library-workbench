"""Resumable local-media merge wizard, shared by the desktop and standalone entry."""
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import ttk, filedialog
from tkinter.scrolledtext import ScrolledText
import library_migration as migration

from project_paths import state_root, default_export
DEFAULT_DB = str(Path.home() / 'Music' / 'Apple Music' / 'Apple Music Library.musiclibrary' / 'Library.musicdb')
DEFAULT_SOURCE = str(Path.home() / 'Music' / 'Apple Music' / 'Media')


def _enable_dpi():
    if os.name != 'nt':
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _pick_font(root):
    try:
        from tkinter import font as tkfont
        fams = set(tkfont.families(root))
    except Exception:
        fams = set()
    for name in ('Microsoft YaHei UI', '微软雅黑', 'Microsoft YaHei', 'PingFang SC', 'Noto Sans CJK SC', 'SimHei'):
        if name in fams:
            return name
    return 'TkDefaultFont'


def default_session(database, source=None, output=None):
    db = Path(database).absolute()
    protected = [db.parent] + [Path(value).absolute() for value in (source,output) if value]
    for parent in list(db.parents)[1:]:
        root = parent / 'MovpkgMusic Sessions'
        if not any(root.is_relative_to(path) or path.is_relative_to(root) for path in protected):
            return root / datetime.now().strftime('%Y-%m-%d/music-merge/%H%M%S-%f')
    return ''


def session_view(raw):
    """Read the on-disk workflow outside Tk; operational checks remain in migration."""
    if not raw:
        return set(), {}, '请选择一个新的任务目录，或重新打开已有任务目录以恢复进度。'
    folder = Path(raw)
    if not folder.exists():
        return {'begin'}, {}, '新任务 · 确认以上路径无误后，请点击“① 核对并建立任务”。'
    if not (folder / 'session.json').is_file():
        return set(), {}, '该目录已存在，但缺少 session.json。请选择已有任务目录，或更换一个新的任务目录。'

    def receipt(name):
        path = folder / name
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError(name + ' 格式无效')
        return data

    state = receipt('session.json')
    plan = state['plan']
    tracks = plan['tracks']
    skipped = state['already_linked']
    if state.get('version') != 2 or not isinstance(tracks, list) or not isinstance(skipped, list):
        raise ValueError('任务版本或曲目列表无效')
    fields = {'database': state['database'], 'source': plan['source_root'], 'output': plan['output_root']}
    if not all(isinstance(value, str) and value.strip() for value in fields.values()):
        raise ValueError('任务路径无效')
    summary = f'本任务待关联 {len(tracks)} 首，已关联跳过 {len(skipped)} 首。'
    if not tracks:
        return set(), fields, summary + '全部曲目均已完成关联，无需导入。'
    prepared = receipt('prepared.json')
    candidate = receipt('candidate-checks.json')
    installed = receipt('installed.json')
    applied = installed is not None
    if receipt('rollback.json') is not None:
        return set(), fields, summary + '已回退至合并前资料库快照，音频文件均已保留。'
    if receipt('rollback-journal.json') is not None:
        return {'rollback'}, fields, summary + '上次退回中断，请再次点击“回退库记录”完成恢复。'
    if not applied and receipt('install-journal.json') is not None:
        if candidate is None:
            raise ValueError('切换日志缺少候选核验记录')
        actions = {'apply'}
        if not (folder / 'registered-before-apply.musicdb').exists():
            actions.add('candidate')
        return actions, fields, summary + '上次切换资料库中断，请再次点击“④ 应用合并”；若切换前资料库已变更，可重新执行“③ 生成合并方案”。'
    if applied:
        if not candidate or prepared is None:
            raise ValueError('已应用的任务缺少准备或候选记录')
        allowed = {'verify', 'rollback'}
        ids = {row['original_id'] for row in tracks}
        verified = False
        for path in sorted(folder.glob('verification-*.json'), reverse=True):
            try:
                record = receipt(path.name)
                rows = record.get('tracks', [])
                if (record.get('ok') is True and record.get('candidate_sha256') == candidate['candidate_sha256']
                        and len(rows) == len(ids) and {r['original_id'] for r in rows if r.get('verified')} == ids):
                    verified = True
                    break
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
        retire_phases = [(receipt('retire-' + row['original_id'] + '.json') or {}).get('phase') for row in tracks]
        retired = sum(p == 'recycled' for p in retire_phases)
        interrupted_retire = any(p in ('intent', 'staged') for p in retire_phases)
        if verified and retired < len(tracks):
            allowed.add('recycle-sources')
        if retired == len(tracks):
            phase = f'已全部回收 {retired}/{len(tracks)} 个加密源文件。如需回退，请先从 Windows 回收站还原原暂存文件。'
        elif interrupted_retire:
            phase = f'已回收 {retired}/{len(tracks)} 个源文件（上次回收曾中断），可点击“验证后回收”继续完成。'
        elif retired:
            phase = f'已回收 {retired}/{len(tracks)} 个源文件，可继续回收其余源文件。'
        else:
            phase = '关联验证已通过，可试听确认后再点击“验证后回收”。' if verified else '合并已应用，请点击“⑤ 验证关联”核对资料库与音频。'
        return allowed, fields, summary + phase
    if candidate is not None:
        if prepared is None:
            raise ValueError('候选核验记录缺少导入副本记录')
        return {'candidate', 'apply'}, fields, summary + '合并方案已生成，可点击“④ 应用合并”；若资料库有新变动可重新生成。'
    if prepared is not None:
        if prepared.get('state') != 'ready_for_import' or not prepared.get('destination'):
            raise ValueError('准备记录尚未完成')
        return {'candidate', 'open-import'}, fields, summary + '请在 Apple Music 导入准备目录，登记完成后退出应用，再点“③ 生成合并方案”。'
    return {'prepare'}, fields, summary + '任务已建立，下一步请点击“② 准备导入副本”。'


class MergePanel:
    def __init__(self, window, source=DEFAULT_SOURCE, output=None):
        self.window = window
        self.busy = False
        self.closing = False
        self.cancel = threading.Event()
        self.events = queue.Queue()
        self.font_ui = _pick_font(window)
        self._init_style()

        window.title('本地 ALAC 合并到 Apple Music · 资料库向导')
        window.geometry('1040x800')
        window.minsize(860, 680)

        box = ttk.Frame(window, padding=16)
        box.pack(fill='both', expand=True)
        box.columnconfigure(0, weight=1)
        box.rowconfigure(3, weight=1)

        # 顶栏标题
        header = ttk.Frame(box)
        header.grid(row=0, column=0, sticky='ew', pady=(0, 8))
        ttk.Label(header, text='Apple Music 资料库合并向导', font=(self.font_ui, 15, 'bold')).pack(anchor='w')
        ttk.Label(
            header,
            text='把已校验的本地 ALAC 关联回原歌曲条目，保留原持久 ID、收藏、播放次数与歌单，自动移除本次临时重复条目。',
            foreground='#5c667a',
            wraplength=960,
        ).pack(anchor='w', pady=(3, 0))

        # 一、路径与任务会话
        path_box = ttk.LabelFrame(box, text='一、选择路径与任务目录（重开已有任务时前三项自动回填并锁定）', padding=(12, 8))
        path_box.grid(row=1, column=0, sticky='ew', pady=(0, 8))
        path_box.columnconfigure(1, weight=1)

        resource = default_session(DEFAULT_DB,source or DEFAULT_SOURCE,output or default_export())
        self._default_session = str(resource)
        self.values = {
            key: tk.StringVar(value=value)
            for key, value in (
                ('source', source or DEFAULT_SOURCE),
                ('output', output or str(default_export())),
                ('database', DEFAULT_DB),
                ('session', str(resource)),
            )
        }
        self.fields = []
        self.path_fields = {}
        self._view_id = 0
        self.allowed = set()
        self._refresh_timer = None
        self._last_error = None

        rows = (
            ('source', '原加密源目录'),
            ('output', '已导出 ALAC 目录'),
            ('database', 'Apple Music 库文件'),
            ('session', '任务目录（同盘/可恢复）'),
        )
        for row, (key, label) in enumerate(rows):
            ttk.Label(path_box, text=label).grid(row=row, column=0, sticky='w', padx=(0, 10), pady=4)
            entry = ttk.Entry(path_box, textvariable=self.values[key])
            entry.grid(row=row, column=1, sticky='ew', pady=4)
            button = ttk.Button(path_box, text='选择…', command=lambda k=key: self.pick(k))
            button.grid(row=row, column=2, padx=(8, 0), pady=4)
            self.fields.extend((entry, button))
            self.path_fields[key] = (entry, button)

        # 二、合并步骤与状态
        flow_box = ttk.LabelFrame(box, text='二、按顺序执行合并（操作前请正常退出 Apple Music 与 Apple Devices）', padding=(12, 8))
        flow_box.grid(row=2, column=0, sticky='ew', pady=(0, 8))
        flow_box.columnconfigure(0, weight=1)

        self.status = tk.StringVar(value='请先正常退出 Apple Music 和 Apple Devices，再核对路径并建立任务。')
        self.status_label = ttk.Label(flow_box, textvariable=self.status, font=(self.font_ui, 9, 'bold'), foreground='#1d5fa7', wraplength=960)
        self.status_label.grid(row=0, column=0, sticky='w', pady=(0, 8))

        first = ttk.Frame(flow_box)
        first.grid(row=1, column=0, sticky='w', pady=3)
        ttk.Label(first, text='第 1 阶段（准备）：', foreground='#5c667a').pack(side='left', padx=(0, 6))

        second = ttk.Frame(flow_box)
        second.grid(row=3, column=0, sticky='w', pady=3)
        ttk.Label(second, text='第 2 阶段（合并）：', foreground='#5c667a').pack(side='left', padx=(0, 6))

        tools = ttk.Frame(flow_box)
        tools.grid(row=4, column=0, sticky='w', pady=(6, 0))
        ttk.Label(tools, text='清理、恢复与控制：', foreground='#5c667a').pack(side='left', padx=(0, 6))

        self.buttons = {}
        for parent, key, title in (
            (first, 'begin', '① 核对并建立任务'),
            (first, 'prepare', '② 准备导入副本'),
            (second, 'candidate', '③ 生成合并方案'),
            (second, 'apply', '④ 应用合并'),
            (second, 'verify', '⑤ 验证关联'),
        ):
            button = ttk.Button(parent, text=title, command=lambda k=key: self.run(k))
            button.pack(side='left', padx=(0, 8))
            self.buttons[key] = button

        self.open_button = ttk.Button(first, text='打开导入目录', command=self.open_import)
        self.open_button.pack(side='left', padx=(4, 0))
        self.fields.append(self.open_button)

        ttk.Label(
            flow_box,
            text='导入指引：完成步骤②后，点击“打开导入目录”确认位置，在 Apple Music 中按 Ctrl+Shift+O 导入该文件夹；待本地歌曲登记完成后正常退出 Apple Music，再执行步骤③。',
            foreground='#5c667a',
            wraplength=960,
        ).grid(row=2, column=0, sticky='w', pady=(4, 6))

        self.buttons['recycle-sources'] = ttk.Button(tools, text='验证后回收 MOVPKG / M4P', command=lambda: self.run('recycle-sources'))
        self.buttons['recycle-sources'].pack(side='left', padx=(0, 8))
        self.buttons['rollback'] = ttk.Button(tools, text='回退库记录', command=lambda: self.run('rollback'))
        self.buttons['rollback'].pack(side='left', padx=(0, 8))

        refresh_btn = ttk.Button(tools, text='刷新任务进度', command=self.refresh)
        refresh_btn.pack(side='left', padx=(0, 8))
        self.fields.append(refresh_btn)

        self.stop = ttk.Button(tools, text='停止当前步骤', command=self.request_stop, state='disabled')
        self.stop.pack(side='left')

        # 三、执行日志与说明
        log_box = ttk.LabelFrame(box, text='三、执行日志与安全边界说明', padding=(10, 6))
        log_box.grid(row=3, column=0, sticky='nsew')
        log_box.columnconfigure(0, weight=1)
        log_box.rowconfigure(0, weight=1)

        self.log = ScrolledText(log_box, wrap='word', height=11, state='disabled', font=(self.font_ui, 9))
        self.log.grid(row=0, column=0, sticky='nsew')
        self.append(
            '安全边界与操作提示：\n'
            '• 任务目录保存合并前快照、进度回执与核验结果，中断后重新选择同一任务目录即可续作。\n'
            '• 仅移除本次新导入的临时重复条目，绝不按歌名模糊去重；其他曲目记录逐字节原样保留。\n'
            '• 应用后可先打开 Apple Music 试听检查，再退出并执行“验证后回收”（源包仅移入 Windows 回收站）。\n'
            '• 回退要求活动库未发生其他新编辑且原加密源仍完整存在；回退不会删除已导出的本地音频。\n'
            '• 云端状态与 iPod / 设备同步需在 Apple Music / Apple Devices 中另行确认。'
        )

        self.values['session'].trace_add('write', self.session_changed)
        for key in ('database','source','output'):
            self.values[key].trace_add('write',self._paths_changed)
        self.refresh()
        window.protocol('WM_DELETE_WINDOW', self.close)
        self._poll_timer = window.after(100, self.poll)
        window.bind('<Destroy>', self._cancel_timers, add='+')

    def _init_style(self):
        if isinstance(self.window, tk.Tk):
            st = ttk.Style(self.window)
            try:
                st.theme_use('vista')
            except Exception:
                pass
            base = (self.font_ui, 9)
            self.window.option_add('*Font', f'{{{self.font_ui}}} 9')
            st.configure('.', font=base)
            st.configure('TLabelframe.Label', font=(self.font_ui, 9, 'bold'))

    def _set_status(self, message, tone='info'):
        colors = {'info': '#1d5fa7', 'ok': '#1f7a38', 'warn': '#9a5b00', 'err': '#c02b2b'}
        self.status.set(message)
        try:
            self.status_label.configure(foreground=colors.get(tone, '#1d5fa7'))
        except Exception:
            pass

    def append(self, message):
        self.log.configure(state='normal')
        self.log.insert('end', str(message) + '\n')
        self.log.see('end')
        self.log.configure(state='disabled')

    def pick(self, key):
        path = (
            filedialog.askopenfilename(parent=self.window, title='选择 Apple Music 的 Library.musicdb', filetypes=[('Music database', '*.musicdb')])
            if key == 'database'
            else filedialog.askdirectory(parent=self.window)
        )
        if path:
            if key == 'session' and not (Path(path) / 'session.json').is_file():
                path = str(Path(path) / ('music-merge-' + datetime.now().strftime('%Y%m%d-%H%M%S-%f')))
            self.values[key].set(path)
    def _paths_changed(self,*_):
        current=self.values['session'].get()
        database=self.values['database'].get().strip()
        if not database or current!=self._default_session or self.busy or getattr(self,'_binding_session',False):
            return
        suggested=default_session(database,self.values['source'].get().strip(),self.values['output'].get().strip())
        self._default_session=str(suggested)
        self.values['session'].set(self._default_session)

    def _set_actions(self, allowed):
        self.allowed = allowed
        for key, button in self.buttons.items():
            button.configure(state='normal' if key in allowed else 'disabled')
        self.open_button.configure(state='normal' if 'open-import' in allowed else 'disabled')

    def session_changed(self, *_):
        if self.busy:
            return
        self._view_id += 1
        self._last_error = None
        self._set_actions(set())
        self._set_status('正在读取任务进度…', 'info')
        if self._refresh_timer is not None:
            self.window.after_cancel(self._refresh_timer)
        self._refresh_timer = self.window.after(160, self.refresh)

    def refresh(self):
        if self.busy:
            return
        if self._refresh_timer is not None:
            self.window.after_cancel(self._refresh_timer)
            self._refresh_timer = None
        raw = self.values['session'].get().strip()
        self._view_id += 1
        version = self._view_id
        self._set_actions(set())

        def read_view():
            try:
                result = session_view(raw)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                result = set(), {}, '任务文件无法读取：' + str(exc)
            self.events.put(('view', (version, result)))

        threading.Thread(target=read_view, daemon=True).start()

    def _show_view(self, version, result):
        if self.busy or version != self._view_id:
            return
        allowed, fields, message = result
        self._binding_session=True
        for key, widgets in self.path_fields.items():
            if key in fields:
                self.values[key].set(fields[key])
            for widget in widgets:
                widget.configure(state='disabled' if key in fields else 'normal')
        self._binding_session=False
        self._set_actions(allowed)
        if self._last_error:
            self._set_status(self._last_error, 'err')
        elif '无法读取' in message or '缺少 session.json' in message:
            self._set_status(message, 'err')
        elif '中断' in message:
            self._set_status(message, 'warn')
        elif '已全部回收' in message or '已验证' in message or '验证已通过' in message or '无需导入' in message:
            self._set_status(message, 'ok')
        else:
            self._set_status(message, 'info')

    def run(self, kind):
        if self.busy or kind not in self.allowed:
            return
        self._last_error = None
        args = {key: var.get().strip() for key, var in self.values.items()}
        if not args['session'] or kind == 'begin' and not all(args.values()):
            self._set_status('请先完整填写加密源目录、ALAC 目录、库文件与任务目录。', 'warn')
            return
        session = Path(args['session'])

        def log(message):
            self.events.put(('log', message))

        def work():
            if kind == 'open-import':
                ready = migration.prepared_files(session, cancel=self.cancel)
                os.startfile(ready['destination'])
                return '已打开通过核对的导入目录：' + ready['destination']
            if kind == 'begin':
                plan = migration.make_plan(args['database'], args['output'], args['source'], cancel=self.cancel, log=log)
                if not plan['tracks']:
                    raise ValueError('没有可合并的音频。')
                state = migration.begin(args['database'], plan, session, cancel=self.cancel, log=log)
                return f'核对完成：待关联 {len(state["plan"]["tracks"])} 首；已关联跳过 {len(state["already_linked"])} 首。'
            if kind == 'prepare':
                state = json.loads((session / 'session.json').read_text(encoding='utf-8'))
                if not state['plan']['tracks']:
                    raise ValueError('本任务所有音频都已关联，无需导入。')
                destination = session / 'local-music'
                if destination.exists():
                    destination = session / ('local-music-' + datetime.now().strftime('%H%M%S-%f'))
                result = migration.prepare(session, destination, cancel=self.cancel, log=log)
                return f'已准备 {len(result["results"])} 首兼容 ALAC；请导入 ' + result['destination']
            if kind == 'candidate':
                result = migration.build_candidate(session, cancel=self.cancel, log=log)
                return f'合并方案核验通过：将关联 {len(result["linked"])} 首原条目，移除同数的临时登记记录。'
            if kind == 'apply':
                migration.apply(session, cancel=self.cancel)
                return '合并已应用并通过即时核验。可打开 Apple Music 试听确认，退出后再执行“⑤ 验证关联”或回收源文件。'
            if kind == 'verify':
                result = migration.verify(session, cancel=self.cancel, log=log)
                return f'关联核验通过 {len(result["tracks"])} 首，临时重复记录为 0（设备同步需另行验证）。'
            if kind == 'rollback':
                migration.rollback(session)
                return '已恢复合并前资料库记录，已导出的音频文件全部保留。'
            result = migration.recycle_sources(session, cancel=self.cancel, log=log)
            moved = sum(not row.get('skipped') for row in result)
            skipped = sum(bool(row.get('skipped')) for row in result)
            return f'原加密源已移入 Windows 回收站 {moved} 个（此前已回收跳过 {skipped} 个），未清空回收站。'

        self.busy = True
        self.cancel.clear()
        self._set_status('正在执行当前步骤，请勿同时打开或修改 Apple Music 资料库…', 'info')
        for widget in self.fields + list(self.buttons.values()):
            widget.configure(state='disabled')
        self.stop.configure(state='normal')

        def worker():
            try:
                self.events.put(('done', work()))
            except Exception as exc:
                self.events.put(('error', str(exc)))
            finally:
                self.events.put(('idle', None))

        threading.Thread(target=worker, daemon=True).start()

    def request_stop(self):
        self.cancel.set()
        self._set_status('已请求停止。若正处于资料库切换阶段，将先安全完成当前写入再停止。', 'warn')

    def open_import(self):
        self.run('open-import')

    def poll(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == 'idle':
                    self.busy = False
                    if self.closing:
                        self.window.destroy()
                        return
                    for widget in self.fields:
                        widget.configure(state='normal')
                    self.stop.configure(state='disabled')
                    self.refresh()
                elif kind == 'view':
                    self._show_view(*value)
                else:
                    self.append(('未完成：' if kind == 'error' else '') + str(value))
                    if kind == 'error':
                        self._last_error = '未完成：' + str(value)
                    if kind != 'log':
                        self._set_status(self._last_error or str(value), 'err' if kind == 'error' else 'ok')
        except queue.Empty:
            pass
        if self.window.winfo_exists():
            self._poll_timer = self.window.after(100, self.poll)

    def _cancel_timers(self, event):
        if event.widget is self.window:
            for timer in (self._poll_timer, self._refresh_timer):
                if timer is not None:
                    self.window.after_cancel(timer)

    def close(self):
        if self.busy:
            self.closing = True
            self.request_stop()
            return
        self.window.destroy()


def open_panel(app):
    current = getattr(app, '_library_panel', None)
    if current is not None and current.winfo_exists():
        current.lift()
        current.focus_force()
        return
    app._library_panel = tk.Toplevel(app.root)
    src = app.var_target.get().strip() or DEFAULT_SOURCE
    out = app.var_out.get().strip() or str(default_export())
    app._library_merge_controller = MergePanel(app._library_panel, src, out)


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Apple Music 资料库合并向导')
    parser.add_argument('--smoke',action='store_true',help='构建合并向导后退出')
    args = parser.parse_args()
    _enable_dpi()
    root = tk.Tk()
    panel = MergePanel(root)
    if args.smoke:
        root.after(300, panel.close)
    root.mainloop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
