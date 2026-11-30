"""Tk 界面任务扩展：主线程快照输入，后台计算，队列更新控件。"""
from __future__ import annotations
import copy
import io
import json
import os
import queue
import threading
import time
from dataclasses import asdict
from pathlib import Path
from tkinter import END, StringVar, BooleanVar, Menu, filedialog, messagebox, ttk
import ui_support as U
from recycle_policy import RecycleDirectory
from file_state import atomic_json, identity, package_digest, digest
import export_store as store
from net_state import task_scope
from project_paths import state_root, default_export, resource_root


class TaskUI:
    def _init_tasks(self):
        self.cancel_event = threading.Event()
        self._main_thread = threading.get_ident()
        self._wrapper_url = self.opt.wrapper
        self._wrapper_online = False
        self._checking_wrapper = False
        self._starting_wrapper = False
        self._service_generation = 0
        self._logs = []
        self._records = []
        self._checked = set()
        self._row_data = {}
        self._scan_root = None
        self._present_keys = set()
        self._visible_controls = []
        self._detached = set()
        self._steps = {}
        self._active_kind = ''
        self._settings = {}
        self._closing = False
        self._settings_path = state_root() / 'gui-settings.json'
        try:
            self._settings = json.loads(self._settings_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass

    def _build_task_buttons(self, parent, cancel_parent=None):
        for name, text, command in [
            ('btn_preview', '预览输出', self.do_preview),
            ('btn_retag', '更新音乐信息', lambda: self.do_decrypt(retag=True)),
            ('btn_album', '修正专辑', self.choose_album),
            ('btn_cancel', '停止任务', self.cancel_task),
        ]:
            stop = name == 'btn_cancel'
            b = ttk.Button(
                (cancel_parent or parent) if stop else parent,
                text=text,
                command=command,
                style='Stop.TButton' if stop else 'TButton',
            )
            b.pack(side='right' if stop else 'left', padx=(0, 6) if not stop else 2)
            setattr(self, name, b)
        self.btn_stop = self.btn_cancel
        self.btn_cancel.configure(state='disabled')
        self.var_steps = StringVar(value='① 环境检查：未开始　② 离线包检查：未开始　③ 抽检解密：未开始　④ 导出音频：未开始')
        self.lbl_steps = ttk.Label(self.root, textvariable=self.var_steps, style='Muted.TLabel')
        self.lbl_steps.pack(fill='x', padx=14, pady=(2, 0))

    def _build_list_tools_without_before(self, frame):
        tools = ttk.Frame(frame)
        tools.pack(side='top', fill='x', pady=(0, 4))
        for text, cmd in [('勾选可见', lambda: self._select_all(True)), ('取消可见', lambda: self._select_all(False))]:
            button = ttk.Button(tools, text=text, command=cmd)
            button.pack(side='left', padx=(0, 4))
            self._visible_controls.append(button)
        ttk.Label(tools, text='筛选：', style='Muted.TLabel').pack(side='left', padx=(8, 2))
        self.var_filter = StringVar(value='全部')
        combo = ttk.Combobox(tools, textvariable=self.var_filter, state='readonly', width=10,
                             values=['全部', '已解密', '失败', '未处理'])
        combo.pack(side='left', padx=(0, 6))
        combo.bind('<<ComboboxSelected>>', lambda e: self._filter_rows())
        self.var_selection = StringVar()
        ttk.Label(tools, textvariable=self.var_selection, style='H.TLabel').pack(side='right', padx=4)
        self.tree.bind('<Button-1>', self._toggle_check)
        self.tree.bind('<space>', self._toggle_check)
        self.tree.bind('<Button-3>', self._context_menu)
        self.tree.configure(selectmode='extended')

    def _build_log_tools(self, frame):
        bar = ttk.Frame(frame)
        bar.pack(fill='x', pady=(0, 4))
        self.var_log_query = StringVar()
        self.var_level = StringVar(value='全部')
        self.var_follow = BooleanVar(value=True)
        ttk.Label(bar, text='搜索').pack(side='left', padx=(0, 4))
        entry = ttk.Entry(bar, textvariable=self.var_log_query, width=20)
        entry.pack(side='left')
        entry.bind('<KeyRelease>', lambda e: self._render_logs())
        level = ttk.Combobox(bar, textvariable=self.var_level, width=7, state='readonly', values=['全部', '信息', '警告', '错误'])
        level.pack(side='left', padx=6)
        level.bind('<<ComboboxSelected>>', lambda e: self._render_logs())
        ttk.Checkbutton(bar, text='自动滚动', variable=self.var_follow).pack(side='left', padx=(4, 10))
        for text, command in [
            ('查看历史报告', self.show_report),
            ('导出报告…', self.export_report),
            ('导出日志…', self.export_logs),
            ('复制日志', self.copy_logs),
            ('清空', self.clear_logs),
        ]:
            ttk.Button(bar, text=text, command=command).pack(side='right', padx=(4, 0))

    def open_library_bridge(self):
        import library_merge_ui
        library_merge_ui.open_panel(self)


    def _restore_settings(self):
        for key in ('target', 'out', 'prewarm'):
            if key in self._settings:
                getattr(self, 'var_' + key).set(self._settings[key])
        stop = self._settings.get('stop_owned_service_on_exit',
                                  self._settings.get('kill_on_exit', True) and not self._settings.get('keep_alive', False))
        self.var_kill_on_exit.set(bool(stop))
        self._refresh_steps()

    def _persist_settings(self):
        try:
            self._ui_into_opt()
        except Exception as exc:
            self.log('部分处理选项未能保存，已保留上次设置：' + str(exc), 'warn')
        self._settings.update({k: getattr(self, 'var_' + k).get() for k in
                               ('target', 'out', 'prewarm')})
        self._settings['stop_owned_service_on_exit'] = bool(self.var_kill_on_exit.get())
        for key in ('keep_alive','kill_on_exit'):
            self._settings.pop(key,None)
        atomic_json(self._settings_path,self._settings)

    def _save_options(self, opt):
        self._wrapper_url = opt.wrapper
        opt.lyrics = bool(self.var_lyrics.get())
        opt.prefer_local_cover = bool(self.var_local_cover.get())
        opt.disc_subdirs = bool(self.var_disc_dirs.get())
        opt.filename_format = {'保留离线包文件名': 'source', '碟号-轨号 曲名': 'disc_track_title'}.get(self.var_filename.get(), 'source')
        opt.out_quality = self._quality_map.get(self.var_quality.get(), '16/48000')
        recent = self._settings.get('recent', [])
        target = self.var_target.get().strip()
        if target:
            recent = [target] + [p for p in recent if p != target]
            self._settings['recent'] = recent[:12]
            self._recent_box.configure(values=recent[:12])
        snapshot = copy.deepcopy(opt)
        # 单独写快照，避免 UI 后续编辑改变正在运行任务的参数。
        previous=getattr(self,'_config_save_thread',None)
        def save():
            try:
                if previous is not None:previous.join()
                snapshot.save()
            except Exception as exc:
                self.q.put(('log', ('设置未能保存，已保留原配置：' + str(exc), 'warn')))
        self._config_save_thread = threading.Thread(target=save, daemon=True)
        self._config_save_thread.start()
        return snapshot

    def _set_service_status(self, text, color):
        self.lbl_status.configure(text=text, foreground=color)
        top = getattr(self, 'lbl_top_status', None)
        if top is not None:
            top.configure(text=text, foreground=color)

    @staticmethod
    def _format_duration(seconds):
        try:
            total = max(0, int(round(float(seconds or 0))))
        except (TypeError, ValueError):
            return '--:--'
        if total <= 0:
            return '--:--'
        mins, secs = divmod(total, 60)
        return f'{mins}:{secs:02d}'

    def _refresh_steps(self):
        self.var_steps.set('　'.join(f'{n} {label}：{self._steps.get(kind, "未开始")}' for n, label, kind in
                                   [('①', '环境检查', 'selftest'), ('②', '离线包检查', 'probe'),
                                    ('③', '抽检解密', 'testkey'), ('④', '导出音频', 'decrypt')]))

    def run_bg(self, fn, kind):
        if self.busy:
            self.log('当前任务尚未结束，请等待完成或点击“停止任务”。', 'warn')
            return
        from gui import QueueLog
        self.cancel_event.clear()
        self._active_kind = kind
        self._steps[kind] = '进行中'
        self._refresh_steps()
        self.set_busy(True)
        self.pb.configure(value=0)
        self.lbl_pb.configure(text='任务进行中…')
        self.btn_cancel.configure(state='normal')
        self._started = time.monotonic()
        def worker():
            outcome = '完成'
            try:
                with task_scope(self.cancel_event):fn(QueueLog(self.q))
                if self.cancel_event.is_set():
                    outcome = '已停止'
            except Exception as exc:
                import decrypt_movpkg as E
                outcome = '已停止' if isinstance(exc, E.TaskCancelled) else '失败'
                self.q.put(('log', (str(exc), 'err' if outcome == '失败' else 'warn')))
            finally:
                self.q.put(('task_finished', (kind, outcome)))
        threading.Thread(target=worker, daemon=True).start()

    def cancel_task(self):
        if self.busy:
            self.cancel_event.set()
            self.btn_cancel.configure(state='disabled', text='正在停止…')
            self.set_status('正在停止…已完成音频会保留，当前暂存文件将移入回收站。')

    def _task_message(self, tag, payload):
        if tag == 'status':
            if '停止' in payload[0] or '未运行' in payload[0] or '退出' in payload[0]:
                self._wrapper_online = False
            return False
        if tag == 'call':
            payload()
        elif tag == 'task_finished':
            kind, outcome = payload
            self._steps[kind] = outcome
            if kind == 'login' and outcome != '完成':
                self._inline_end()
            self._refresh_steps()
            self.set_busy(False)
            self.btn_cancel.configure(state='disabled', text='停止任务')
            self._update_actions()
            if outcome == '完成' and kind in ('scan','probe'):
                progress = f'扫描完成 · {len(self.packages)} 首'
            else:
                progress = '任务' + outcome
            self.lbl_pb.configure(text=progress)
            self.set_status(outcome)
        elif tag == 'scan_packages':
            target, packages = payload
            root = Path(target).absolute()
            previous = self._checked.copy() if self._scan_root == root else None
            self._clear_package_rows()
            self._scan_root = root
            self.packages = packages
            self._present_keys = set(map(str,packages))
            self._checked = self._present_keys.copy() if previous is None else previous & self._present_keys
            self._update_actions()
        elif tag == 'records':
            self._records = payload
        elif tag == 'selftest_result':
            self._settings['last_selftest'] = payload
            checks = payload.get('checks', [])
            passed = sum(bool(c.get('ok')) for c in checks)
            summary = f'{passed}/{len(checks)} 项通过'
            self.lbl_selftest.configure(text='最近环境检查：' + summary)
            self.log('环境检查结果：' + summary, 'ok' if passed == len(checks) else 'err')
        elif tag == 'wrapper_checked':
            url, st, silent = payload
            self._checking_wrapper = False
            if url != self.var_wrapper.get().strip():
                return True
            self._wrapper_online = bool(st.get('ready'))
            ready = self._wrapper_online
            if ready:
                message = '服务就绪 · ' + ', '.join(st['regions'])
            elif st.get('ok'):
                message = '服务运行中 · 尚无可用账号地区'
            elif st.get('reachable'):
                message = '服务响应异常 · ' + str(st.get('error', '未知错误'))
            else:
                message = '服务未连接'
            self._set_service_status(message, '#0a7d00' if ready else '#a06000')
            self._update_actions()
            if not silent:
                self.log(message, 'ok' if ready else 'warn')
        elif tag == 'album_candidates':
            self._show_candidates(payload)
        elif tag == 'preview_result':
            self._show_preview(*payload)
        else:
            return False
        return True

    def log(self, msg, tag=None):
        if threading.get_ident() != self._main_thread:
            self.q.put(('log', (str(msg), tag)))
            return
        text = str(msg)
        self._logs.append((text, tag or 'dim'))
        if len(self._logs) > 10000:
            self._logs = self._logs[-8000:]
            self._render_logs()
        if self._matches_log(text, tag):
            self.txt.insert(END, text + '\n', tag or ())
            if self.var_follow.get():
                self.txt.see(END)
        lf = os.environ.get('MOVPKG_GUI_LOGFILE')
        if lf:
            try:
                with open(lf, 'a', encoding='utf-8') as f:
                    f.write(text + '\n')
            except OSError:
                pass

    def _matches_log(self, text, tag):
        level = self.var_level.get()
        return self.var_log_query.get().casefold() in text.casefold() and (level == '全部' or
               level == '错误' and tag == 'err' or level == '警告' and tag == 'warn' or
               level == '信息' and tag not in ('err', 'warn'))

    def _render_logs(self):
        self.txt.delete('1.0', END)
        for text, tag in self._logs:
            if self._matches_log(text, tag):
                self.txt.insert(END, text + '\n', tag)
        if self.var_follow.get():
            self.txt.see(END)

    def clear_logs(self):
        self._logs.clear()
        self.txt.delete('1.0', END)

    def copy_logs(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.txt.get('1.0', 'end-1c'))
        self.set_status('日志已复制到剪贴板。')

    def export_logs(self):
        p = filedialog.asksaveasfilename(title='导出运行日志', defaultextension='.log', filetypes=[('日志文件', '*.log')])
        if p:
            path = Path(p)
            if path.suffix.lower() != '.log' or any(v.suffix.lower() == '.movpkg' for v in (path, *path.parents)):
                raise ValueError('请选择独立的 .log 文件。')
            with path.open('x', encoding='utf-8') as f:
                f.write('\n'.join(text for text, _ in self._logs))
            self.log('日志已导出：' + str(path), 'ok')
            self.set_status('日志已导出。')

    def export_report(self):
        if not self._records:
            raise ValueError('当前还没有可导出的任务报告。请先运行导出、复验或打开历史报告。')
        p = filedialog.asksaveasfilename(title='导出任务报告', defaultextension='.csv', filetypes=[('CSV 表格', '*.csv'), ('HTML 网页', '*.html')])
        if p:
            U.export_report(self._records, p)
            self.log('任务报告已导出：' + str(p), 'ok')
            self.set_status('任务报告已导出。')


    def _apply_row(self, kw):
        key = kw['name']
        kw = dict(self._row_data.get(key,{}),**kw)
        self._row_data[key] = kw
        iid = self.rows.get(key)
        values = [Path(key).name if c == 'name' else kw.get(c, '') for c in ('name', 'spec', 'dur', 'size', 'status', 'key', 'verify')]
        status = kw.get('status', '')
        tags = ('ok',) if status.startswith('✔') else ('bad',) if status.startswith('✘') else ()
        if not iid or not self.tree.exists(iid):
            iid = self.tree.insert('', END, values=values, tags=tags)
            self.rows[key] = iid
        else:
            self.tree.item(iid, values=values, tags=tags)
        self.tree.item(iid, text='☑' if key in self._checked else '☐')
        self._filter_row(key,iid,self.var_filter.get())

    def _select_all(self, selected):
        if self.busy:
            return
        visible = set(self.tree.get_children())
        keys = {key for key, iid in self.rows.items() if iid in visible and key in self._present_keys}
        if selected:
            self._checked.update(keys)
        else:
            self._checked.difference_update(keys)
        for key in keys:
            self.tree.item(self.rows[key], text='☑' if selected else '☐')
        self._update_actions()

    def _toggle_check(self, event):
        if self.busy:
            return 'break'
        if event.keysym == 'space':
            ids = set(self.tree.selection())
        elif self.tree.identify_column(event.x) == '#0':
            ids = {self.tree.identify_row(event.y)}
        else:
            return
        keys = {key for key, iid in self.rows.items() if iid in ids and key in self._present_keys}
        self._checked.symmetric_difference_update(keys)
        for key in keys:
            self.tree.item(self.rows[key], text='☑' if key in self._checked else '☐')
        self._update_actions()
        return 'break'


    def _filter_rows(self):
        mode = self.var_filter.get()
        for key, iid in self.rows.items():
            self._filter_row(key, iid, mode)
        self._update_actions()

    def _filter_row(self, key, iid, mode):
        status = self._row_data.get(key, {}).get('status', '')
        show = (mode == '全部' or mode == '已解密' and status.startswith('✔') or mode == '失败' and status.startswith('✘') or mode == '未处理' and not status.startswith(('✔', '✘')))
        if show and iid in self._detached:
            self.tree.reattach(iid, '', END)
            self._detached.discard(iid)
        elif not show and iid not in self._detached:
            self.tree.detach(iid)
            self._detached.add(iid)


    def _sort_column(self, col):
        reverse = getattr(self, '_sort_reverse', False)
        for index, iid in enumerate(sorted(self.tree.get_children(), key=lambda i: self.tree.set(i, col).casefold(), reverse=reverse)):
            self.tree.move(iid, '', index)
        self._sort_reverse = not reverse

    def _context_menu(self, event):
        iid = self.tree.identify_row(event.y)
        key = next((k for k, v in self.rows.items() if v == iid), None)
        if not key:
            return
        self.tree.selection_set(iid)
        menu = Menu(self.root, tearoff=False)
        parent = Path(key).parent
        can_run = not self.busy and key in self._present_keys and bool(self.var_out.get().strip())
        menu.add_command(
            label='打开源包所在文件夹',
            state='normal' if parent.exists() else 'disabled',
            command=lambda: os.startfile(str(parent)),
        )
        menu.add_command(
            label='打开输出文件夹',
            state='normal' if self.var_out.get().strip() else 'disabled',
            command=self.open_out,
        )
        menu.add_separator()
        menu.add_command(
            label='单独导出这一首',
            state='normal' if can_run else 'disabled',
            command=lambda: self.do_decrypt(only=[Path(key)]),
        )
        menu.add_command(
            label='单独补抓这一首歌词',
            state='normal' if can_run else 'disabled',
            command=lambda: self.refetch_lyrics(key),
        )
        menu.tk_popup(event.x_root, event.y_root)

    def scan(self, kind="scan"):
        p = self._need_target()
        if not p:
            return
        if self.f_in.winfo_ismapped():
            self._inline_end()
        out = self._output_root() if self.var_out.get().strip() else None
        def job(lg):
            import decrypt_movpkg as E
            if not p.exists():
                raise FileNotFoundError('离线包位置不存在：' + str(p))
            packages = E.collect_packages(p)
            previous = {}
            report = out / store.MANIFEST if out else None
            if report and report.exists():
                try:
                    previous = {identity(row['path']): row for row in json.loads(report.read_text(encoding='utf-8')) if row.get('path') and store.bound(row)}
                except (ValueError, KeyError) as exc:
                    lg('旧清单无法读取：'+str(exc),'warn')
            lg.q.put(('scan_packages',(p, packages)))
            for i, pkg in enumerate(packages, 1):
                E.check_cancel(self.cancel_event)
                info = E.probe_package(pkg) if kind == 'probe' else U.quick_probe_package(pkg)
                record = previous.get(identity(pkg), {})
                existing = False
                if record.get('verified_after_tag'):
                    try:
                        existing = (Path(record['out']).is_file() and digest(record['out'],self.cancel_event)==record['audio_sha256']
                                    and package_digest(pkg,self.cancel_event)==record['source_sha256'])
                    except (OSError,ValueError) as exc:
                        lg('成品或源暂无法核对：'+str(exc),'warn')
                lg.row(name=str(pkg), spec=self._display_spec(info) if info.get('ok') else '',
                       dur=self._format_duration(info.get('duration', 0)),
                       status=('✔ 已导出' if existing else '源包未下载完整' if info.get('complete') is False else info.get('status_hint') or '待处理') if info.get('ok') else '✘ ' + str(info.get('error', '无法读取')),
                       size=f'{info.get("encrypted_bytes", 0)/1048576:.1f} MB')
                lg.progress(i, len(packages), f'正在扫描 {i}/{len(packages)} · {pkg.stem[:24]}')
            current = {identity(pkg) for pkg in packages}
            scope = p.parent if p.suffix.lower() in ('.movpkg','.m4p') else p
            for source_key, record in previous.items():
                old = Path(record['path'])
                if source_key not in current and old.is_relative_to(scope) and not old.exists():
                    lg.row(name=record['path'], status='源包未找到',
                           verify='成品保留' if Path(record.get('out', '')).is_file() else '成品未找到')
            lg(f'扫描完成：共找到 {len(packages)} 个离线包。', 'ok' if packages else 'warn')
        self.run_bg(job, kind)

    def _selection_snapshot(self,target):
        return (self._scan_root == Path(target).absolute(), set(map(str,self.packages)), self._checked.copy())

    @staticmethod
    def _collect_selected(target,snapshot):
        import decrypt_movpkg as E
        same, scanned, checked = snapshot
        packages = E.collect_packages(target)
        if same or (scanned and scanned == set(map(str,packages))):
            return [pkg for pkg in packages if str(pkg) in checked]
        return packages

    def _selected_packages(self,target):
        return TaskUI._collect_selected(target,TaskUI._selection_snapshot(self,target))

    def do_preview(self):
        p = self._need_target()
        if not p:
            return
        opt = self._ui_into_opt()
        out = self._output_root()
        # 只在主线程复制选择集，后台不得读取 Tk。
        selection = self._selection_snapshot(p)
        def job(lg):
            pkgs = self._collect_selected(p,selection)
            if not pkgs:
                raise ValueError('还没有勾选曲目。请返回曲目列表，选择要处理的音乐。')
            rows, _ = U.preview(pkgs, out, opt, self.cancel_event, lg)
            lg.q.put(('preview_result', (rows,p,out,opt)))
        self.run_bg(job, 'preview')

    def _show_preview(self, rows, target, output, options):
        self._inline_begin('导出预览 · 核对目标路径（尚未写入任何文件）')
        from tkinter.scrolledtext import ScrolledText
        total = sum(r.get('estimated_bytes', 0) for r in rows)
        ttk.Label(
            self._in_body,
            text=f'共 {len(rows)} 首曲目，源加密体积合计约 {total/1048576:.1f} MB；确认无误后可直接开始导出。',
            style='H.TLabel',
        ).pack(anchor='w', pady=(0, 6))
        text = ScrolledText(self._in_body, height=6, wrap='none', font=(self.font_ui, 9))
        text.pack(fill='both', expand=True)
        for index, row in enumerate(rows, 1):
            text.insert(END, f'{index:>2}. {row.get("out", row)}\n')
            if row.get('source', '').lower().endswith('.m4p'):
                text.insert(END, '    说明：' + row['source_mode'] + '\n')
        text.configure(state='disabled')
        bar = ttk.Frame(self._in_body)
        bar.pack(fill='x', pady=(8, 0))
        def start_from_preview():
            if self.busy:
                return
            self._inline_end()
            if (not self.var_target.get().strip() or not self.var_out.get().strip()
                    or Path(self.var_target.get().strip()).absolute()!=target
                    or self._output_root()!=output or self._ui_into_opt()!=options):
                self.set_status('路径或选项已变化，请重新预览。')
                self.log('已取消旧预览，请重新核对当前输出。','warn')
                return
            self.do_decrypt(only=[Path(row['source']) for row in rows],
                            expected_paths={identity(row['source']):identity(row['out']) for row in rows})
        ttk.Button(bar, text='确认并开始导出', command=start_from_preview, style='Accent.TButton').pack(side='left')
        ttk.Button(bar, text='返回曲目列表', command=self._inline_end).pack(side='right')

    def do_decrypt(self, retag=False, only=None, expected_paths=None):
        p = self._need_target()
        if not p:
            return
        if self.f_in.winfo_ismapped():
            self._inline_end()
        opt = self._ui_into_opt()
        out = self._output_root()
        selection = self._selection_snapshot(p)
        def job(lg):
            import decrypt_movpkg as E
            pkgs = list(only) if only is not None else self._collect_selected(p,selection)
            if not pkgs:
                raise ValueError('未选择曲目，请扫描目标并勾选需要处理的曲目。')
            rows, albums = U.preview(pkgs, out, opt, self.cancel_event, lg)
            destinations = {row['source']: Path(row['out']) for row in rows if row.get('source')}
            if expected_paths is not None and {identity(k):identity(v) for k,v in destinations.items()}!=expected_paths:
                raise ValueError('曲目或输出路径与预览不符。请重新预览。')
            lg(f'运行预览：{len(rows)} 个文件，约 {sum(r["estimated_bytes"] for r in rows)/1048576:.1f} MB')
            for row in rows:
                lg(('  样本将写入 _samples；完整目标 ' if opt.frags and not retag else '  → ') + row['out'])
            results = []
            out.mkdir(parents=True, exist_ok=True)
            try:
                album_locks = {folder: threading.Lock() for folder in albums}
                loaded = set()
                from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
                def process(pkg):
                    with task_scope(self.cancel_event):return process_track(pkg)
                def process_track(pkg):
                    E.check_cancel(self.cancel_event)
                    lg.row(name=str(pkg), status='正在更新信息' if retag else '正在导出')
                    try:
                        destination = destinations.get(str(pkg))
                        skip_cover = not retag and opt.skip_existing and destination and destination.exists() and destination.stat().st_size > 1024
                        with album_locks[pkg.parent]:
                            if pkg.parent not in loaded and not skip_cover:
                                E.check_cancel(self.cancel_event)
                                albums[pkg.parent] = U.load_album_cover(albums[pkg.parent], pkg.parent, opt)
                                loaded.add(pkg.parent)
                            album = albums[pkg.parent]
                        return U.retag_one(pkg, out, opt, album, self.cancel_event) if retag else E.decrypt_one_track(pkg, out, opt, album, log=lg, max_frags=opt.frags, cancel=self.cancel_event)
                    except E.TaskCancelled:
                        raise
                    except Exception as exc:
                        return dict(name=pkg.name, path=str(pkg), ok=False, reason=str(exc))
                with ThreadPoolExecutor(max_workers=opt.jobs) as pool:
                    pending = {pool.submit(process, pkg): pkg for pkg in pkgs}
                    while pending:
                        done, _ = wait(pending, timeout=.1, return_when=FIRST_COMPLETED)
                        for future in done:
                            pkg = pending.pop(future)
                            try:
                                result = future.result()
                            except E.TaskCancelled:
                                results.append(dict(name=pkg.name, path=str(pkg), ok=False, cancelled=True, reason='用户手动停止任务'))
                                lg.row(name=str(pkg), status='已停止')
                                continue
                            results.append(result)
                            if result.get('lyrics_error'):
                                lg('歌词暂不可用，音频已保留：' + str(result['lyrics_error']), 'warn')
                            lg.row(name=str(pkg), status=('片段已生成' if result.get('sample') else '✔ 信息一致' if result.get('unchanged') else '✔ 完成') if result.get('ok') else '✘ ' + result.get('reason', '未完成'),
                                   key=result.get('key_source', ''), verify='通过' if result.get('verified') is True else '')
                        completed = len(results)
                        elapsed = time.monotonic() - self._started
                        eta = elapsed / completed * (len(pkgs)-completed) if completed else None
                        current = next(iter(pending.values())).stem if pending else '处理结束'
                        text = f'已处理 {completed}/{len(pkgs)} 首 · {current[:20]} · 已用 {elapsed:.0f}s'
                        text += f' / 预计剩余 {eta:.0f}s' if eta is not None else ' / 正在估算剩余时间'
                        lg.progress(completed, len(pkgs), text)
                        if self.cancel_event.is_set():
                            for future in pending:
                                future.cancel()
                            # 正在运行的工作会在安全点停止；保留已经成功提交的结果。
                            for future, pkg in list(pending.items()):
                                try:
                                    result = future.result()
                                    results.append(result)
                                    lg.row(name=str(pkg), status='✔ 完成' if result.get('ok') else '✘ 未完成')
                                except Exception:
                                    results.append(dict(name=pkg.name, path=str(pkg), ok=False, cancelled=True, reason='用户手动停止任务'))
                                    lg.row(name=str(pkg), status='已停止')
                            pending.clear()
                            E.check_cancel(self.cancel_event)
                lg.progress(len(pkgs), len(pkgs), '处理完成')
                lg(f'完成：成功 {sum(bool(r.get("ok")) for r in results)}/{len(pkgs)}')
            finally:
                lg.q.put(('records', results))
                U.save_task_report(out, results, 'retag' if retag else 'decrypt')



            if any(not r.get('ok') for r in results):
                raise ValueError('部分曲目未完成，请按“失败”筛选并查看原因后重试。')
        self.run_bg(job, 'retag' if retag else 'decrypt')

    def do_verify_all(self):
        out = self._output_root()
        def job(lg):
            import decrypt_movpkg as E
            if not out.is_dir():
                raise ValueError('输出目录不存在，请先选择已有音频库。')
            files = sorted(p for p in out.rglob('*.m4a') if not any(s.startswith('.') or s in ('_samples','reports') for s in p.relative_to(out).parts))
            if not files:
                raise ValueError('目录内没有 .m4a 文件，请选择音频库。')
            rows = []
            for i, path in enumerate(files, 1):
                E.check_cancel(self.cancel_event)
                ok, detail = E.verify_audio(path, self.cancel_event)
                try:
                    missing = U.check_tags(path)
                except Exception as exc:
                    missing = [str(exc)]
                valid = ok is True and not missing
                rows.append(dict(name=path.name, out=str(path), ok=valid, verified=ok,
                                 verify_detail=detail, reason='缺少标签：' + '、'.join(missing) if missing else ''))
                lg(f'[{"OK" if valid else "BAD"}] {path}: {detail}' + (' 缺少标签：' + '、'.join(missing) if missing else ''), 'ok' if valid else 'err')
                lg.progress(i, len(files), f'校验 {i}/{len(files)}')
            lg.q.put(('records', rows))
            lg(f'校验完成：{sum(r["ok"] for r in rows)}/{len(rows)} 通过')
            if not all(r['ok'] for r in rows):raise ValueError('部分成品校验失败，详情见任务记录。')
        self.run_bg(job, 'verify')

    def _check_wrapper(self, silent=False):
        if self._checking_wrapper:
            return
        self._checking_wrapper = True
        url = self.var_wrapper.get().strip()
        self._wrapper_url = url
        def check():
            import decrypt_movpkg as E
            st = E.wrapper_status(url, timeout=3)
            self.q.put(('wrapper_checked', (url, st, silent)))
        threading.Thread(target=check, daemon=True).start()

    def _prewarm(self):
        if self.var_prewarm.get() and self.var_wdir.get().strip():
            self.start_wrapper()

    def start_wrapper(self):
        if self._starting_wrapper or (self.wrapper_proc and self.wrapper_proc.poll() is None):
            self.log('解密服务正在启动或运行，请等待状态更新。', 'dim')
            return
        self._starting_wrapper = True
        self._service_generation += 1
        generation = self._service_generation
        self._boot_attempts = 0
        url = self.var_wrapper.get().strip()
        self._wrapper_url = url
        directory = self.var_wdir.get().strip()
        from urllib.parse import urlsplit
        try:
            parsed = urlsplit(url)
            port = parsed.port or 80
        except ValueError:
            self._starting_wrapper = False
            self.log('服务地址格式不正确，例如 http://127.0.0.1:12340。', 'warn')
            return
        if parsed.hostname not in ('127.0.0.1', 'localhost', '::1') or port != 12340:
            self._starting_wrapper = False
            self.log('自动启动适用于本机 12340 端口。其他服务地址请在对应机器启动后刷新状态。', 'warn')
            return
        accel = self._accel_args()
        def launch():
            import decrypt_movpkg as E
            try:
                st = E.wrapper_status(url, timeout=3)
                if st.get('ok'):
                    self.q.put(('wrapper_checked', (url, st, False)))
                    return
                exe = E.find_wrapper_exe(directory)
                if not exe:
                    raise ValueError('找不到 wrapper 程序，请选择 wrapper 目录。')
                if E.port_listeners(12340):
                    raise ValueError('端口 12340 已占用但服务无响应，请核对服务地址和占用程序。')
                self.q.put(('call', lambda: self._launch_wrapper(exe, accel,generation=generation)))
            except Exception as exc:
                self.q.put(('log', (str(exc), 'err')))
            finally:
                self.q.put(('call', lambda: setattr(self, '_starting_wrapper', False)))
        threading.Thread(target=launch, daemon=True).start()

    def choose_album(self):
        self._inline_begin('手动修正专辑映射（仅针对当前单个专辑目录）')
        default_query = ''
        raw = self.var_target.get().strip()
        if raw:
            tp = Path(raw)
            default_query = tp.parent.name if tp.suffix.lower() in ('.movpkg', '.m4p') else tp.name
        self._album_query = StringVar(value=default_query)
        ttk.Label(
            self._in_body,
            text='输入专辑关键词、数字专辑 ID 或 Apple Music 专辑链接，搜索后核对封面与曲目再保存映射：',
            style='Muted.TLabel',
        ).pack(anchor='w', pady=(0, 6))
        row = ttk.Frame(self._in_body)
        row.pack(fill='x')
        entry = ttk.Entry(row, textvariable=self._album_query, width=42)
        entry.pack(side='left', fill='x', expand=True, padx=(0, 8))
        entry.bind('<Return>', lambda _e: self._search_album())
        entry.focus_set()
        ttk.Button(row, text='搜索 / 查询', command=self._search_album, style='Accent.TButton').pack(side='left', padx=(0, 6))
        ttk.Button(row, text='返回曲目列表', command=self._inline_end).pack(side='left')

    def _search_album(self):
        p = self._need_target()
        if not p:
            return
        query = self._album_query.get().strip()
        if not query:
            raise ValueError('请先输入专辑关键词、数字专辑 ID 或 Apple Music 链接。')
        import re
        album_url = re.search(r'/album/(?:[^/]+/)?(\d+)', query)
        if album_url:
            query = album_url.group(1)
        opt = self._ui_into_opt()
        folder = p.parent if p.suffix.lower() in ('.movpkg','.m4p') else p
        def job(lg):
            import decrypt_movpkg as E
            packages = E.collect_packages(folder)
            if not packages or any(v.parent != folder for v in packages):
                raise ValueError('请先选择单个专辑目录，不能对整库指定同一张专辑。')
            if query.isdigit():
                candidates = [dict(album_id=query)]
            else:
                candidates = E.search_album_candidates(query, opt.country)[:8]
            for candidate in candidates:
                E.check_cancel(self.cancel_event)
                tracks, common = E.fetch_album_meta(candidate['album_id'], opt.country)
                candidate.update(tracks=tracks, common=common)
                try:
                    url = E.artwork_url(common, 100)
                    candidate['image'] = E.fetch_bytes(url) if url else None
                except Exception:
                    candidate['image'] = None
            lg.q.put(('album_candidates', (folder, packages, candidates, opt)))
        self.run_bg(job, 'album_search')


    def _save_album_choice(self, folder, packages, candidate, opt):
        def job(lg):
            U.validate_album(packages, candidate['tracks'])
            U.save_album(opt.album_map, folder, packages, candidate['album_id'])
            lg('专辑映射已保存；以后优先读取此映射。', 'ok')
            lg.q.put(('call', self._inline_end))
        self.run_bg(job, 'album_save')

    def _build_extra_options(self, options, inputs):
        self.var_lyrics = BooleanVar(value=self.opt.lyrics)
        self.var_local_cover = BooleanVar(value=self.opt.prefer_local_cover)
        self.var_disc_dirs = BooleanVar(value=self.opt.disc_subdirs)
        self.var_filename = StringVar(value={'source': '保留离线包文件名', 'disc_track_title': '碟号-轨号 曲名'}.get(self.opt.filename_format, '保留离线包文件名'))
        self.var_theme = StringVar(value=self._settings.get('theme', '浅色'))
        for col, text, variable in [
            (0, '嵌入同步歌词（句子时间轴）', self.var_lyrics),
            (1, '优先使用同目录封面', self.var_local_cover),
            (3, '多碟按 Disc N 分目录', self.var_disc_dirs),
        ]:
            ttk.Checkbutton(options, text=text, variable=variable).grid(row=4, column=col, sticky='w', padx=(0, 6), pady=2)
        ttk.Label(options, text='音频文件名').grid(row=5, column=0, sticky='w', pady=3)
        ttk.Combobox(options, textvariable=self.var_filename, state='readonly', values=['保留离线包文件名', '碟号-轨号 曲名'], width=22).grid(row=5, column=1, columnspan=2, sticky='w')
        ttk.Label(options, text='界面主题').grid(row=5, column=3, sticky='e', padx=(0, 6))
        theme = ttk.Combobox(options, textvariable=self.var_theme, state='readonly', values=['浅色', '暗色'], width=8)
        theme.grid(row=5, column=4, sticky='w')
        theme.bind('<<ComboboxSelected>>', lambda e: self._apply_theme())
        # ---- 输出音质：**单个档位**（位深 + 采样率组合）----
        # 语义：源音质不高于所选档位 → 不转换；高于 → 转成该档位。
        presets = list(self.opt.quality_choices())
        self._quality_map = dict(presets)
        self._quality_rev = {v: k for k, v in presets}
        cur = str(self.opt.out_quality or '16/48000')
        self.var_quality = StringVar(value=self._quality_rev.get(cur, presets[2][0]))
        ttk.Label(options, text='输出音质上限').grid(row=6, column=0, sticky='w', pady=4)
        ttk.Combobox(options, textvariable=self.var_quality, state='readonly',
                     values=[label for label, _v in presets], width=24).grid(
            row=6, column=1, columnspan=2, sticky='w')
        ttk.Label(options, text='源音质不高于该档位时保持原规格，高于时才降采样至该档位',
                  style='Muted.TLabel').grid(row=6, column=3, columnspan=2, sticky='w')

        recent = self._settings.get('recent', [])
        self.var_recent = StringVar()
        ttk.Label(inputs, text='最近使用').grid(row=2, column=0, sticky='w', padx=(0, 10), pady=4)
        box = ttk.Combobox(inputs, textvariable=self.var_recent, values=recent, state='readonly')
        box.grid(row=2, column=1, sticky='ew', pady=4)
        self._recent_box = box
        box.bind('<<ComboboxSelected>>', lambda e: self.var_target.set(self.var_recent.get()))
        browse = ttk.Button(inputs, text='浏览音乐库并扫描…', command=self.scan_library)
        browse.grid(row=2, column=2, columnspan=2, padx=(6, 0), sticky='ew')
        self._path_controls.append(browse)

        foot = ttk.Frame(inputs)
        foot.grid(row=3, column=0, columnspan=4, sticky='ew', pady=(4, 0))
        self.lbl_selftest = ttk.Label(foot, text='最近环境检查：' + self._selftest_summary(), style='Muted.TLabel')
        self.lbl_selftest.pack(side='left')
        ttk.Label(
            foot,
            text='建议流程：选目录 → 扫描并勾选 → 预览输出 → 开始导出',
            style='Muted.TLabel',
        ).pack(side='right')
        self._apply_theme()

    def _apply_theme(self):
        style = ttk.Style(self.root)
        dark = self.var_theme.get() == '暗色'
        if dark:
            style.theme_use('clam')
            bg, surface, fg, muted, border = '#1f242d', '#2b3240', '#eef2f6', '#9aa6b8', '#3c4556'
            self.root.configure(background=bg)
            style.configure('.', background=bg, foreground=fg, fieldbackground=surface, bordercolor=border)
            style.configure('TFrame', background=bg)
            style.configure('TLabelframe', background=bg, bordercolor=border)
            style.configure('TLabelframe.Label', background=bg, foreground=fg, font=(self.font_ui, 9, 'bold'))
            style.configure('TLabel', background=bg, foreground=fg)
            style.configure('TCheckbutton', background=bg, foreground=fg)
            style.map('TCheckbutton', background=[('active', bg)], foreground=[('disabled', '#6f7a8a')])
            style.configure('TButton', background='#343c4c', foreground=fg, bordercolor=border, padding=(8, 3))
            style.map('TButton', background=[('active', '#424c60'), ('disabled', '#282e39')], foreground=[('disabled', '#6f7a8a')])
            style.configure('TEntry', fieldbackground=surface, foreground=fg, insertcolor=fg)
            style.map('TEntry', fieldbackground=[('disabled', '#262c36')], foreground=[('disabled', '#7f8b9c')])
            style.configure('TCombobox', fieldbackground=surface, foreground=fg, background='#343c4c', arrowcolor=fg)
            style.map('TCombobox', fieldbackground=[('readonly', surface), ('disabled', '#262c36')], foreground=[('readonly', fg), ('disabled', '#7f8b9c')])
            style.configure('TSpinbox', fieldbackground=surface, foreground=fg, arrowcolor=fg)
            style.configure('TNotebook', background=bg, bordercolor=border)
            style.configure('TNotebook.Tab', background='#29303c', foreground=muted, padding=(12, 5))
            style.map('TNotebook.Tab', background=[('selected', bg)], foreground=[('selected', fg)])
            style.configure('TPanedwindow', background=bg)
            style.configure('Treeview', background=surface, foreground=fg, fieldbackground=surface, rowheight=26)
            style.configure('Treeview.Heading', background='#29303c', foreground=fg, font=(self.font_ui, 9, 'bold'))
            style.map('Treeview', background=[('selected', '#345a88')], foreground=[('selected', '#ffffff')])
        else:
            try:
                style.theme_use('vista')
            except Exception:
                style.theme_use('clam')
            self.root.configure(background='#f0f0f0')
            style.configure('.', font=(self.font_ui, 9))
            style.configure('TLabelframe.Label', font=(self.font_ui, 9, 'bold'))
            style.configure('Treeview', rowheight=25)
            style.configure('Treeview.Heading', font=(self.font_ui, 9, 'bold'))
        self._settings['theme'] = self.var_theme.get()
        style.configure('Title.TLabel', font=(self.font_ui, 16, 'bold'))
        style.configure('H.TLabel', font=(self.font_ui, 10, 'bold'))
        style.configure('Muted.TLabel', foreground='#9aa6b8' if dark else '#5c667a')
        style.configure('Accent.TButton', font=(self.font_ui, 9, 'bold'))
        style.configure('Stop.TButton', foreground='#ff6b6b' if dark else '#d92d20', font=(self.font_ui, 9, 'bold'))
        if hasattr(self, 'tree'):
            for tag, color in ([('ok', '#7ee787'), ('bad', '#ff7b72'), ('run', '#79c0ff')] if dark else [('ok', '#1f7a38'), ('bad', '#c02b2b'), ('run', '#1d5fa7')]):
                self.tree.tag_configure(tag, foreground=color)

    def scan_library(self):
        chosen=filedialog.askdirectory(parent=self.root,initialdir=self.var_target.get() or str(Path.home()/'Music'))
        if not chosen:return
        self.var_target.set(chosen)
        self.scan()

    def refetch_lyrics(self, key):
        pkg = Path(key)
        opt = self._ui_into_opt()
        out = self._output_root()
        def job(lg):
            import decrypt_movpkg as E
            import catalog_id as CID
            album = E.resolve_album(opt, pkg.parent, log=lg)
            path = U.output_path(pkg, out, opt, album)
            got = CID.resolve_package(pkg) or {}
            # 在暂存副本上抓取歌词，失败不改成品。
            from dataclasses import replace
            result = U.retag_one(pkg, out, replace(opt, lyrics=True), album, self.cancel_event)
            if not result['ok'] or result.get('lyrics_error'):
                raise ValueError(result.get('lyrics_error') or result.get('reason'))
            lg('歌词已更新：' + str(path), 'ok')
        self.run_bg(job, 'lyrics')


    def _clear_package_rows(self):
        for iid in self.rows.values():
            self.tree.delete(iid)
        self.rows.clear()
        self._row_data.clear()
        self._detached.clear()
        self._present_keys.clear()
        self._checked.clear()
        self.packages = []

    def _target_changed(self):
        target = self.var_target.get().strip()
        if self._scan_root is not None and (not target or Path(target).absolute() != self._scan_root):
            self._clear_package_rows()
            self._scan_root = None
            if hasattr(self, 'var_filter'):
                self.var_filter.set('全部')
        if hasattr(self, 'var_recent') and self.var_recent.get() != target:
            self.var_recent.set('')
        self._records = []
        for key in ('probe','testkey','decrypt'):
            self._steps.pop(key,None)
        self._refresh_steps()
        self._update_actions()

    def _output_changed(self):
        self._records = []
        self._steps.pop('decrypt',None)
        self._refresh_steps()
        for key, row in list(self._row_data.items()):
            if row.get('verify') or str(row.get('status','')).startswith('✔'):
                self._apply_row(dict(name=key,status='输出位置已更改，待核对',verify=''))
        self._update_actions()

    def _update_actions(self):
        idle = not self.busy and not self._closing
        target = bool(self.var_target.get().strip())
        output = bool(self.var_out.get().strip())
        scanned = self._scan_root is not None
        chosen = target and (not scanned or bool(self._checked))
        if scanned:
            hidden = len(self._detached)
            selection = f'已选 {len(self._checked)} / {len(self._present_keys)} 首' + (f'（当前筛选隐藏 {hidden} 首）' if hidden else '')
        elif target:
            selection = '尚未扫描，直接处理将包含该目录下全部曲目'
        else:
            selection = '请先选择离线包位置'
        self.var_selection.set(selection)
        actions = {'btn_selftest': True, 'btn_scan': target, 'btn_probe': target,
                   'btn_test': chosen, 'btn_album': target,
                   'btn_go': chosen and output, 'btn_preview': chosen and output,
                   'btn_retag': chosen and output, 'btn_verifyall': output,
                   'btn_open_out': output, 'btn_merge': True}
        for name, enabled in actions.items():
            getattr(self,name).configure(state='normal' if idle and enabled else 'disabled')
        for widget in self._path_controls:
            widget.configure(state='normal' if idle else 'disabled')
        self._recent_box.configure(state='readonly' if idle else 'disabled')
        for widget in self._visible_controls:
            widget.configure(state='normal' if idle and self._present_keys else 'disabled')
        for button in self._service_buttons:
            button.configure(state='normal' if idle else 'disabled')
        owned = self.wrapper_proc is not None and (self.wrapper_proc.poll() is None or self._job_owner is self.wrapper_proc)
        self.btn_stop_service.configure(state='normal' if idle and owned else 'disabled')


    @staticmethod
    def _display_spec(info):
        dims = info.get('dims') or {}
        if not dims:
            return str(info.get('codec') or '未知规格')
        rate = dims.get('sample_rate', 0) / 1000
        return f'{str(info.get("codec") or "ALAC").upper()} · {dims.get("bit_depth", "?")}位 / {rate:g}kHz / {dims.get("channels", "?")}声道'



    def do_probe(self):
        self.scan(kind='probe')

    def do_testkey(self):
        p = self._need_target()
        if not p:
            return
        opt = self._ui_into_opt()
        selection = self._selection_snapshot(p)
        def job(lg):
            import decrypt_movpkg as E
            packages=self._collect_selected(p,selection)
            if not packages:raise ValueError('没有可验证的选中曲目。')
            result=E.check_sample(packages[:1],opt,fragments=opt.frags or 2,log=lg,cancel=self.cancel_event)[0]
            if not result.get('ok'):raise ValueError(result.get('reason','样本校验失败。'))
        self.run_bg(job, 'testkey')

    def _row_double(self, event):
        if self.busy or self.tree.identify_column(event.x) == '#0':
            return 'break'
        selected = self.tree.selection()
        key = next((key for key, iid in self.rows.items() if iid in selected), None)
        if not key:
            return
        if not self.var_out.get().strip():
            self.set_status('请先设置音频输出目录，再查看导出文件。')
            return
        out = self._output_root()
        # 优先查正式清单，避免仅为定位已有文件而访问网络。
        try:
            for row in store.rows(out):
                if row.get('path') and identity(row['path']) == identity(key) and row.get('out'):
                    found = Path(row['out'])
                    if found.is_file():
                        os.startfile(str(found.parent))
                        return
        except (OSError, ValueError):
            pass
        if key not in self._present_keys:
            self.set_status('该记录的源包和导出文件均未找到。')
            return
        pkg, opt = Path(key), self._ui_into_opt()
        def job(lg):
            import decrypt_movpkg as E
            album = E.resolve_album(opt, pkg.parent, log=lg)
            path = U.output_path(pkg, out, opt, album)
            if not path.exists():
                raise ValueError('尚未找到此曲目的导出文件。请先导出音频，或核对输出目录。')
            lg.q.put(('call', lambda: os.startfile(str(path.parent))))
        self.run_bg(job, 'locate')


    def stop_wrapper(self, quiet=False):
        self._service_generation += 1
        if quiet:
            return self._stop_wrapper_sync(quiet=True)
        if self.wrapper_proc is None:
            self.log('本窗口没有启动解密服务，已保留其他实例。', 'warn')
            return
        self.run_bg(lambda lg: self._stop_wrapper_sync(), 'service_stop')

    def cleanup_stale(self):
        self.run_bg(lambda lg: self._cleanup_stale_sync(), 'service_cleanup')

    def _on_close(self):
        if self._closing:
            return
        self._closing = True
        self._service_generation += 1
        self._update_actions()
        self.cancel_event.set()
        self.set_status('正在保存设置并结束任务，请稍候…')
        merge=getattr(self,'_library_merge_controller',None)
        if merge and merge.busy:merge.request_stop()
        def finish_when_idle():
            if self.busy or merge and merge.busy:
                self.root.after(100, finish_when_idle)
                return
            try:
                self._persist_settings()
            except OSError as exc:
                self.log('设置未能保存：' + str(exc), 'warn')
            stop = bool(self.var_kill_on_exit.get())
            from gui import _create_kill_on_close_job
            if not stop:
                if self.kill_job:
                    _create_kill_on_close_job(keep=True, job=self.kill_job)
            def cleanup():
                saving = getattr(self, '_config_save_thread', None)
                if saving:
                    saving.join()
                if stop and self.wrapper_proc is not None:
                    try:self._stop_wrapper_sync(quiet=True)
                    except Exception as exc:
                        def failed(message=str(exc)):
                            self._closing=False
                            self.log('服务尚未停止：'+message,'err')
                            self.set_status('关闭中断，可重试停止本窗口的服务。')
                        self.q.put(('call',failed))
                        return
                self.q.put(('call', self.root.destroy))
            threading.Thread(target=cleanup, daemon=True).start()
        finish_when_idle()


    def _selftest_summary(self):
        result = self._settings.get('last_selftest')
        if not result:
            return '尚未运行'
        checks = result.get('checks', [])
        return f'{sum(bool(c.get("ok")) for c in checks)}/{len(checks)} 项通过'


    def _inline_begin(self, title):
        for widget in self.f_in.winfo_children():
            widget.destroy()
        self.f_in.configure(text=' ' + title + ' ')
        self.f_list.pack_forget()
        self.f_in.pack(fill='both', expand=True)
        self._in_body = ttk.Frame(self.f_in, padding=10)
        self._in_body.pack(fill='both', expand=True)
        return self._in_body

    def _inline_end(self):
        self.f_in.pack_forget()
        self.f_list.pack(fill='both', expand=True)

    @staticmethod
    def _read_number(variable, label, low, high):
        try:
            value = int(variable.get())
        except Exception:
            raise ValueError(f'{label}应为 {low}–{high} 之间的整数。') from None
        if not low <= value <= high:
            raise ValueError(f'{label}应为 {low}–{high} 之间的整数。')
        return value

    def _callback_error(self, kind, value, trace):
        self.log('操作未完成：' + str(value), 'err')
        self.set_status('请检查输入内容后重试；已完成的文件会保留。')

    def show_report(self):
        out = self._output_root()
        def job(lg):
            files = sorted((out / 'reports').glob('*.json'), reverse=True)
            latest = out / '_decrypt-report.json'
            if latest.exists():
                files.insert(0, latest)
            if not files:
                raise ValueError('这里还没有任务报告。请先导出音频或更新音乐信息。')
            lg.q.put(('call', lambda: self._report_history(files)))
        self.run_bg(job, 'report')

    def _report_history(self, files):
        self._inline_begin('任务报告与历史记录')
        bar = ttk.Frame(self._in_body);bar.pack(fill='x', pady=(0, 8))
        selected = StringVar(value=files[0].name)
        combo = ttk.Combobox(bar, textvariable=selected, values=[p.name for p in files], state='readonly', width=48)
        combo.pack(side='left')
        ttk.Button(bar, text='导出这份报告…', command=self.export_report).pack(side='left', padx=8)
        ttk.Button(bar, text='返回曲目列表', command=self._inline_end).pack(side='right')
        columns = ('name','status','verify','album','reason')
        tree = ttk.Treeview(self._in_body, columns=columns, show='headings', height=8)
        for col, label, width in zip(columns, ['曲目','处理结果','音频校验','专辑 ID','说明'], [250,90,90,110,340]):
            tree.heading(col,text=label);tree.column(col,width=width,minwidth=70)
        scroll = ttk.Scrollbar(self._in_body, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=scroll.set);scroll.pack(side='right',fill='y');tree.pack(fill='both',expand=True)
        def load(event=None):
            path = next((p for p in files if p.name == selected.get()), files[0])
            def job(lg):
                rows = json.loads(path.read_text(encoding='utf-8'))
                def render():
                    self._records = rows
                    tree.delete(*tree.get_children())
                    for row in rows:
                        tree.insert('',END,values=(row.get('name',''), '完成' if row.get('ok') else '未完成',
                                    '通过' if row.get('verified') is True else row.get('verify_detail',''),
                                    row.get('album_id',''), row.get('reason','')))
                lg.q.put(('call',render))
            self.run_bg(job,'report_load')
        combo.bind('<<ComboboxSelected>>',load)
        # 等当前“读取历史列表”任务完成后再加载，避免嵌套后台任务。
        def initial_load():
            if self.busy:
                self.root.after(50,initial_load)
            else:
                load()
        self.root.after(50,initial_load)

    def _show_candidates(self, payload):
        folder, packages, candidates, opt = payload
        self._inline_begin('选择正确的专辑')
        ttk.Label(self._in_body,text='核对封面、艺人和专辑名，选定后点击“使用此专辑”。只更新此专辑的映射。').pack(anchor='w',pady=(0,8))
        ttk.Style(self.root).configure('Album.Treeview',rowheight=48)
        tree=ttk.Treeview(self._in_body,columns=('album','artist','id'),show='tree headings',style='Album.Treeview',height=5)
        tree.heading('#0',text='封面');tree.column('#0',width=60,stretch=False)
        for key,label,width in [('album','专辑',420),('artist','艺人',260),('id','专辑 ID',130)]:
            tree.heading(key,text=label);tree.column(key,width=width)
        tree.pack(fill='both',expand=True)
        self._cover_images=[];choices={}
        for candidate in candidates:
            image=None
            if candidate.get('image'):
                from PIL import Image,ImageTk
                bitmap=Image.open(io.BytesIO(candidate['image']));bitmap.thumbnail((40,40))
                image=ImageTk.PhotoImage(bitmap);self._cover_images.append(image)
            common=candidate['common']
            iid=tree.insert('',END,values=(common.get('album',''),common.get('album_artist') or common.get('artist',''),candidate['album_id']),image=image or '')
            choices[iid]=candidate
        def use(event=None):
            selected=tree.selection()
            if not selected:
                self.set_status('请先在列表中选择一张专辑。');return
            self._save_album_choice(folder,packages,choices[selected[0]],opt)
        tree.bind('<Double-1>', use)
        bar=ttk.Frame(self._in_body);bar.pack(fill='x',pady=(8, 0))
        ttk.Button(bar,text='使用此专辑',command=use,style='Accent.TButton').pack(side='left')
        ttk.Button(bar,text='返回曲目列表',command=self._inline_end).pack(side='right')


    def _output_root(self):
        value = self.var_out.get().strip()
        if not value:
            raise ValueError('请先选择音频输出位置，避免把文件写到意外的目录。')
        return Path(value).absolute()
