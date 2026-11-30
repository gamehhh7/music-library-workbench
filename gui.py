"""
gui.py —— Apple Music 离线包解密器（图形界面）

依赖：仅 Python 标准库 tkinter（无需额外安装）
后端：decrypt_movpkg.py（引擎）

启动：python gui.py
      或双击 启动GUI.bat
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from tkinter import (Tk, StringVar, BooleanVar, IntVar, END, N, S, E, W, NS, EW,
                     filedialog, messagebox, Toplevel)
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText

from project_paths import resource_root, state_root, default_export
HERE = resource_root()
if not getattr(sys, 'frozen', False):
    sys.path.insert(0, str(HERE))

import decrypt_movpkg as engine     # noqa: E402
from gui_tasks import TaskUI
from process_owner import spawn_backend

import movpkg_decrypt as MP         # noqa: E402

def _create_kill_on_close_job(keep=False, job=None):
    """Windows Job Object + KILL_ON_JOB_CLOSE。

    把 wrapper 进程放进这个 job：**本 GUI 进程一结束（正常关闭、崩溃、被强杀都算），
    操作系统自动把 job 内所有进程（wrapper 启动器 + 它拉起的 qemu）一起杀掉**，
    不会留下吃内存的孤儿进程。
    """
    if os.name != 'nt':
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [('ReadOperationCount', ctypes.c_ulonglong),
                        ('WriteOperationCount', ctypes.c_ulonglong),
                        ('OtherOperationCount', ctypes.c_ulonglong),
                        ('ReadTransferCount', ctypes.c_ulonglong),
                        ('WriteTransferCount', ctypes.c_ulonglong),
                        ('OtherTransferCount', ctypes.c_ulonglong)]

        class BASIC(ctypes.Structure):
            _fields_ = [('PerProcessUserTimeLimit', ctypes.c_longlong),
                        ('PerJobUserTimeLimit', ctypes.c_longlong),
                        ('LimitFlags', wintypes.DWORD),
                        ('MinimumWorkingSetSize', ctypes.c_size_t),
                        ('MaximumWorkingSetSize', ctypes.c_size_t),
                        ('ActiveProcessLimit', wintypes.DWORD),
                        ('Affinity', ctypes.c_size_t),
                        ('PriorityClass', wintypes.DWORD),
                        ('SchedulingClass', wintypes.DWORD)]

        class EXT(ctypes.Structure):
            _fields_ = [('BasicLimitInformation', BASIC),
                        ('IoInfo', IO_COUNTERS),
                        ('ProcessMemoryLimit', ctypes.c_size_t),
                        ('JobMemoryLimit', ctypes.c_size_t),
                        ('PeakProcessMemoryUsed', ctypes.c_size_t),
                        ('PeakJobMemoryUsed', ctypes.c_size_t)]

        k32.CreateJobObjectW.restype = wintypes.HANDLE
        h = job or k32.CreateJobObjectW(None, None)
        if not h:
            return None
        info = EXT()
        info.BasicLimitInformation.LimitFlags = 0 if keep else 0x2000      # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        if not k32.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):
            return None
        return h
    except Exception:
        return None


def _assign_to_job(job, proc) -> bool:
    if not job or proc is None:
        return False
    try:
        import ctypes
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        return bool(k32.AssignProcessToJobObject(job, int(proc._handle)))
    except Exception:
        return False


APP_TITLE = 'Apple Music 离线音乐管理'

# 每次运行都会出现的无害噪音，在日志里淡化显示（不是错误）
BENIGN_LOG_RE = re.compile(
    r'(externally provided fw_cfg item names'          # QEMU 对 fw_cfg 命名的约定提示
    r'|WHPX: No accelerator found'                     # 本机未启用 WHPX
    r'|failed to initialize whpx'
    r'|whpx acceleration unavailable, falling back to tcg'
    r'|reboot: Power down|rebooting'                   # guest 正常关机
    r'|__bionic_open_tzdata_path|ANDROID_DATA not set'  # guest 内 bionic 噪音
    r'|ANDROID_ROOT not set)',
    re.I)


def _enable_dpi_awareness():
    """开启高 DPI 感知，避免缩放屏上界面发虚。"""
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _pick_ui_font(root) -> str:
    """选一个中英文都能正常显示的字体（不要再让系统做字形回退）。"""
    try:
        from tkinter import font as tkfont
        fams = set(tkfont.families(root))
    except Exception:
        fams = set()
    for name in ('Microsoft YaHei UI', '微软雅黑', 'Microsoft YaHei', 'PingFang SC',
                 'Noto Sans CJK SC', 'Source Han Sans SC', 'SimHei', 'SimSun'):
        if name in fams:
            return name
    return 'TkDefaultFont'


class QueueLog:
    """把后台线程的日志/进度投递到 Tk 主线程。"""

    TAGS = {'ok', 'err', 'warn', 'dim'}

    def __init__(self, q: queue.Queue, tag: str = 'log'):
        self.q = q
        self.tag = tag

    def __call__(self, *parts):
        tag = None
        if len(parts) > 1 and isinstance(parts[-1], str) and parts[-1] in self.TAGS:
            tag = parts[-1]
            parts = parts[:-1]
        msg = ' '.join(str(p) for p in parts)
        self.q.put(('log', (msg, tag)))

    def row(self, **kw):
        self.q.put(('row', kw))

    def progress(self, value=None, maximum=None, text=None):
        self.q.put(('progress', (value, maximum, text)))

    def done(self, kind: str, payload=None):
        self.q.put(('done', (kind, payload)))


class App(TaskUI):
    def __init__(self, root: Tk):
        self.root = root
        self.q: queue.Queue = queue.Queue()
        self.opt = engine.Options.load()
        self.packages: list[Path] = []
        self.rows: dict[str, str] = {}          # name -> tree iid
        self.album: dict | None = None
        self.busy = False
        self._init_tasks()
        self.wrapper_proc: subprocess.Popen | None = None
        # Job Object：把 wrapper 绑到本进程生命周期，GUI 一退出（含崩溃）就自动杀干净
        self.kill_job = _create_kill_on_close_job()
        self._job_owner = None
        self.var_kill_on_exit = BooleanVar(value=True)
        self.var_prewarm = BooleanVar(value=True)       # 界面一开就预热，把 25 秒启动藏起来
        self._last_out_ts = 0.0                         # 最近一次收到 guest 输出的时刻
        self._boot_attempts = 0                          # guest 启动重试计数

        root.title(APP_TITLE)
        root.geometry('1220x740')
        root.minsize(980, 660)
        self._build_style()
        self._build_ui()
        self._load_opt_into_ui()
        self._restore_settings()
        self._drain_timer=self.root.after(80,self._drain)
        root.bind('<Destroy>',self._cancel_drain,add='+')
        self.log('欢迎使用 Apple Music 离线音乐管理。请选择离线包目录后点击“扫描离线包”。')
        self.log('提示：首次使用建议先点“① 检查运行环境”；导出前可用“预览输出”核对目标路径。')
        if self.opt.wrapper_dir and Path(self.opt.wrapper_dir).exists():
            self._check_wrapper(silent=True)

    # ---------------------------------------------------------- 预热/就绪


    # ------------------------------------------------------------------ UI
    def _build_style(self):
        self.font_ui = _pick_ui_font(self.root)
        self.root.option_add('*Font', f'{{{self.font_ui}}} 9')
        self.root.option_add('*TCombobox*Listbox.font', f'{{{self.font_ui}}} 9')
        st = ttk.Style()
        try:
            st.theme_use('vista')
        except Exception:
            pass
        base = (self.font_ui, 9)
        st.configure('.', font=base)
        st.configure('TLabel', font=base)
        st.configure('TButton', font=base)
        st.configure('TCheckbutton', font=base)
        st.configure('TRadiobutton', font=base)
        st.configure('TLabelframe.Label', font=(self.font_ui, 9, 'bold'))
        st.configure('TEntry', font=base)
        st.configure('TCombobox', font=base)
        st.configure('Treeview', font=base, rowheight=23)
        st.configure('Treeview.Heading', font=(self.font_ui, 9, 'bold'))
        st.configure('Title.TLabel', font=(self.font_ui, 16, 'bold'))
        st.configure('Muted.TLabel', foreground='#5c667a')
        st.configure('H.TLabel', font=(self.font_ui, 10, 'bold'))
        st.configure('Big.TButton', font=(self.font_ui, 10))
        st.configure('Accent.TButton', font=(self.font_ui, 9, 'bold'))
        st.configure('Mono.TLabel', font=(self.font_ui, 9))

    def _build_ui(self):
        import gui_layout
        gui_layout.build(self)

    # ------------------------------------------------------------ 配置读写
    def _load_opt_into_ui(self):
        self.var_target.set('')
        self.var_out.set(str(default_export()))
        self.var_wrapper.set(self.opt.wrapper or 'http://127.0.0.1:12340')
        self.var_wdir.set(self.opt.wrapper_dir or '')

    def _ui_into_opt(self) -> engine.Options:
        o = self.opt
        o.wrapper = self.var_wrapper.get().strip()
        o.wrapper_dir = self.var_wdir.get().strip()
        o.wrapper_accel = self.var_accel.get().strip().lower()
        if o.wrapper_accel not in ('whpx', 'tcg'):
            o.wrapper_accel = ''
        o.album_id = self.var_album.get().strip()
        o.country = self.var_country.get().strip() or 'jp'
        o.auto_album = bool(self.var_auto.get())
        o.cover = bool(self.var_cover.get())
        o.cover_size = self._read_number(self.var_csize, '封面边长', 100, 3000)
        o.verify = bool(self.var_verify.get())
        o.skip_existing = bool(self.var_skip.get())
        _org_rev = {'不分类（直接保存）': 'off', '按专辑名': 'album',
                    '按 艺人/专辑': 'artist_album'}
        o.organize = _org_rev.get(self.var_organize.get().strip(), 'album')
        o.jobs = self._read_number(self.var_jobs, '并发任务数', 1, 8)
        t = self.var_frags.get().strip()
        if t and (not t.isdigit() or int(t) < 1):
            raise ValueError('分片上限应为空或正整数；正常导出请留空。')
        o.frags = int(t) if t else None
        return self._save_options(o)

    # ---------------------------------------------------------------- 工具

    def set_status(self, text):
        self.status.configure(text=text)

    def _center_dialog(self, dlg, width: int | None = None, height: int | None = None):
        """把对话框居中到主窗口上方并保持置顶。

        关键点：必须在窗口**已被映射之后**再设置位置，否则 Windows 会用默认位置
        (0,0) 覆盖我们的 geometry 请求；同时整个生命周期保持 topmost，
        否则会被主窗口矩形完全盖住。
        """
        def apply():
            if not dlg.winfo_exists():
                return
            dlg.update_idletasks()
            w = width or max(dlg.winfo_width(), dlg.winfo_reqwidth(), 420)
            h = height or max(dlg.winfo_height(), dlg.winfo_reqheight())
            try:
                px, py = self.root.winfo_rootx(), self.root.winfo_rooty()
                pw, ph = self.root.winfo_width(), self.root.winfo_height()
            except Exception:
                px = py = 0
                pw, ph = 1200, 880
            x = max(0, px + (pw - w) // 2)
            y = max(0, py + (ph - h) // 3)
            try:
                dlg.geometry(f'+{x}+{y}')
                dlg.attributes('-topmost', True)
            except Exception:
                pass
            dlg.lift()
            dlg.focus_force()
            self._reassert_top(dlg)

        dlg.after(80, apply)

    def _reassert_top(self, dlg):
        if not dlg.winfo_exists():
            return
        try:
            dlg.attributes('-topmost', True)
        except Exception:
            pass
        dlg.lift()
        dlg.after(900, lambda: self._reassert_top(dlg))

    # ---------------------------------------------------- 内联输入面板


    def _inline_login(self):
        """登录：Apple ID / 密码 / 开始登录 / 控制台登录（内联，不弹窗，下方日志保持可见）。"""
        body = self._inline_begin('登录 Apple 账号（两步式：先发请求，再输验证码）')
        frm = ttk.Frame(body)
        frm.pack(fill='x')
        ttk.Label(frm, text='Apple ID').grid(row=0, column=0, sticky=W, padx=(0, 8), pady=4)
        v_user = StringVar()
        e_user = ttk.Entry(frm, textvariable=v_user, width=38)
        e_user.grid(row=0, column=1, sticky=W, pady=4)
        ttk.Label(frm, text='密码').grid(row=1, column=0, sticky=W, padx=(0, 8), pady=4)
        v_pwd = StringVar()
        e_pwd = ttk.Entry(frm, textvariable=v_pwd, width=38, show='*')
        e_pwd.grid(row=1, column=1, sticky=W, pady=4)

        msg = ttk.Label(body, justify='left', foreground='#0a5b00', wraplength=960, text=(
            '先点击“开始登录”向 Apple 发起请求；若触发双重认证，下方会自动切换为验证码输入区。\n'
            'Apple 推送验证码有时会延迟，请收到后再输入，等待期间不会自动放弃（可随时在下方日志查看进度）。'))
        msg.pack(anchor=W, pady=(8, 4))
        note = ttk.Label(body, justify='left', foreground='#9a5b00', wraplength=960, text=(
            '安全说明：账号仅用于本机登录 Apple Music 解密服务；临时凭据文件在登录结束后会自动覆写并移入回收站。'))
        note.pack(anchor=W)
        body.bind('<Configure>', lambda event: (msg.configure(wraplength=max(320, event.width - 24)),
                                                note.configure(wraplength=max(320, event.width - 24))))

        btns = ttk.Frame(body)
        btns.pack(anchor=E, pady=(10, 0))

        def go_console():
            user, pwd = v_user.get().strip(), v_pwd.get()
            if not user or not pwd:
                messagebox.showwarning('缺少登录信息', '请先填写 Apple ID 和密码。')
                return
            v_pwd.set('')
            self._inline_end()
            self._login_console(self._wrapper_exe(), user, pwd)

        def go():
            user, pwd = v_user.get().strip(), v_pwd.get()
            if not user or not pwd:
                messagebox.showwarning('缺少登录信息', '请先填写 Apple ID 和密码。')
                return
            v_pwd.set('')
            self._inline_end()
            exe = self._wrapper_exe()
            self.run_bg(lambda lg: self._run_login_gui(exe, user, pwd, lg), 'login')

        ttk.Button(btns, text='取消', command=self._inline_end).pack(side='right', padx=(6, 0))
        ttk.Button(btns, text='改用控制台登录', command=go_console).pack(side='right', padx=(6, 0))
        ttk.Button(btns, text='开始登录', command=go, style='Accent.TButton').pack(side='right')
        e_user.bind('<Return>', lambda _e: e_pwd.focus_set())
        e_pwd.bind('<Return>', lambda _e: go())
        e_user.focus_set()
        v_user.set('')
        return v_user, v_pwd

    def _inline_2fa(self, holder: dict):
        """2FA 验证码输入：只记录等待时间，不自动放弃。"""
        body = self._inline_begin('输入 2FA 验证码')
        ttk.Label(body, text='验证码已推送到你的 Apple 设备', style='H.TLabel').pack(anchor=W)
        row = ttk.Frame(body)
        row.pack(anchor=W, pady=(6, 2))
        ttk.Label(row, text='验证码').pack(side='left', padx=(0, 6))
        v_code = StringVar()
        e = ttk.Entry(row, textvariable=v_code, width=14, font=(self.font_ui, 13))
        e.pack(side='left')
        lbl = ttk.Label(row, text='   （Apple 推送可能延迟几分钟，请耐心等）', foreground='#a06000')
        lbl.pack(side='left', padx=8)
        e.focus_set()

        state = {'elapsed': 0, 'done': False}

        def finish(give_up=False):
            if state['done']:
                return
            state['done'] = True
            code = '' if give_up else v_code.get().strip()
            holder['code'] = code or None
            holder['event'].set()
            self.log('已提交验证码，等待登录结果…' if code else '已放弃本次验证码输入。',
                     'ok' if code else 'warn')
            self._inline_end()

        def tick():
            if state['done'] or not self.f_in.winfo_ismapped():
                return
            state['elapsed'] += 1
            try:
                lbl.configure(text=f'   已等待 {state["elapsed"]} 秒；Apple 推送可能延迟，请耐心等。')
            except Exception:
                return
            self.root.after(1000, tick)

        btns = ttk.Frame(body)
        btns.pack(anchor=E, pady=(6, 0))
        ttk.Button(btns, text='放弃', command=lambda: finish(True)).pack(side='right', padx=4)
        ttk.Button(btns, text='提交', command=finish).pack(side='right')
        e.bind('<Return>', lambda _e: finish())
        self.root.after(1000, tick)

    def set_busy(self, busy: bool):
        self.busy = busy
        self.root.configure(cursor='watch' if busy else 'arrow')
        self._update_actions()


    def _drain(self):
        # 关键：无论处理哪条消息时出什么异常，都必须继续重排自己。
        # 否则（旧版只有 except queue.Empty）一旦有异常逃出，消息泵就永久死掉，
        # 表现为日志不再刷新、按钮一直灰、光标一直转圈。
        try:
            for _ in range(200):
                try:
                    tag, payload = self.q.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_msg(tag, payload)
                except Exception as e:
                    try:
                        self.log(f'!! 界面处理异常（已忽略继续）: {type(e).__name__}: {e}', 'err')
                    except Exception:
                        pass
        finally:
            try:
                if self.root.winfo_exists():
                    self._drain_timer=self.root.after(80,self._drain)
            except Exception:
                pass

    def _cancel_drain(self,event):
        if event.widget is self.root:
            self.root.after_cancel(self._drain_timer)

    def _handle_msg(self, tag, payload):
        if self._task_message(tag, payload):
            return
        if tag == 'log':
            # 兼容两种载荷：('消息', 标签) 或 裸字符串
            if isinstance(payload, tuple):
                msg, tg = payload
            else:
                msg, tg = str(payload), None
            if tg is None:
                if BENIGN_LOG_RE.search(msg):
                    tg = 'dim'                      # 已知无害噪音，淡化
                else:
                    low = msg.lower()
                    tg = ('err' if ('失败' in msg or '异常' in msg or '[x]' in low)
                          else 'ok' if ('[√]' in msg or '解码通过' in msg)
                          else 'warn' if msg.strip().startswith('!')
                          else 'dim')
            self.log(msg, tg)
            if not self.busy and not msg.strip().startswith('[wrapper]'):
                self.set_status(msg[:120])
        elif tag == 'row':
            self._apply_row(payload)
        elif tag == 'progress':
            v, m, txt = payload
            if m:
                self.pb.configure(maximum=m, value=v or 0)
            if txt:
                self.lbl_pb.configure(text=str(txt))
                if not self.cancel_event.is_set():
                    self.set_status(str(txt))
        elif tag == 'login_2fa':
            self._show_2fa_dialog(payload)
        elif tag == 'status':
            self._set_service_status(payload[0], payload[1])
            self._update_actions()
        elif tag == 'done':
            self.set_busy(False)
            self.lbl_pb.configure(text='')
            self.set_status('完成')


    # ------------------------------------------------------------ 选择路径
    def pick_dir(self):
        d = filedialog.askdirectory(title='选择包含 .movpkg / .m4p 的专辑目录')
        if d:
            self.var_target.set(d)

    def pick_pkg(self):
        f = filedialog.askopenfilename(title='选择 .m4p 文件，或 .movpkg 离线包内的任意文件')
        if f:
            p = Path(f)
            if p.suffix.lower() in ('.movpkg','.m4p'):
                target = p
            else:
                target = next((parent for parent in p.parents if parent.name.lower().endswith('.movpkg')), p.parent)
            self.var_target.set(str(target))

    def pick_out(self):
        d = filedialog.askdirectory(title='选择输出目录')
        if d:
            self.var_out.set(d)

    def pick_wdir(self):
        d = filedialog.askdirectory(title='选择 wrapper 程序所在目录')
        if d:
            self.var_wdir.set(d)

    def open_out(self):
        p = self._output_root()
        p.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(p))
        except Exception as e:
            self.log(f'打开失败: {e}', 'err')


    # ------------------------------------------------------------ wrapper
    @staticmethod
    def _accel_label(v: str) -> str:
        v = (v or '').strip().lower()
        return v if v in ('whpx', 'tcg') else '自动'

    def _accel_args(self) -> list:
        """只有明确选了 whpx/tcg 才传 --accel。

        踩过的坑：强制 --accel whpx 时，如果机器没启用 WHPX，QEMU 直接失败退出、
        **不会回退 TCG**（不传 --accel 才会自动回退）。默认必须留空。
        """
        v = self.var_accel.get().strip().lower()
        return ['--accel', v] if v in ('whpx', 'tcg') else []

    def _wrapper_exe(self) -> Path | None:
        return engine.find_wrapper_exe(self.var_wdir.get().strip())


    def do_login(self):
        if self.busy:
            return
        exe = self._wrapper_exe()
        if not exe:
            messagebox.showwarning('未设置解密服务目录', '请先在“解密服务”页签中选择服务程序所在目录。')
            return
        self._inline_login()
        self.log('已展开登录面板：请填写 Apple ID 与密码后点击“开始登录”。', 'dim')

    def _login_console(self, exe, user: str, pwd: str):
        """回退方案：在独立控制台窗口里直接跑登录，验证码在那个窗口里敲。

        为什么需要它：GUI 模式依赖「宿主管道 <-> guest 串口」的 stdin 直通；
        而独立控制台给 QEMU 一个**真正的 TTY**，是最贴近官方用法的路径。
        代价：本工具无法捕获那个窗口的输出，也就看不到 2FA 提示文本——
        提示会直接打印在你眼前的那个窗口里。
        """
        if not exe:
            self.log('找不到 wrapper 启动器，无法控制台登录。', 'err')
            return
        exe = Path(exe)
        args = [str(exe), '--login', f'{user}:{pwd}'] + self._accel_args()
        self.log('已在独立控制台窗口启动登录（不捕获输出）。', 'dim')
        self.log('请在那个窗口里：等待出现 2FA 提示 → 直接输入 6 位验证码 → 回车。', 'warn')
        try:
            proc = subprocess.Popen(args, cwd=str(exe.parent),
                                    creationflags=getattr(subprocess, 'CREATE_NEW_CONSOLE', 0))
        except Exception as e:
            self.log(f'启动控制台失败: {e}', 'err')
            return

        def watch():
            # 该窗口由 QEMU guest 自行关机后退出；退出即擦除明文密码
            try:
                proc.wait()
            except Exception:
                pass
            engine.scrub_args_file(exe.parent, log=lambda m: self.q.put(('log', (m, 'ok'))))
            self.q.put(('log', ('控制台登录窗口已关闭。请前往“解密服务”页签点击“启动服务”，再点击“刷新状态”确认账号就绪。', 'ok')))
        threading.Thread(target=watch, daemon=True).start()

    def _run_login_gui(self, exe, user: str, pwd: str, lg: QueueLog):
        """两步式登录：先发请求，检测到 2FA 提示后再让用户输入。"""
        holder: dict = {'code': None, 'event': threading.Event()}

        def ask():
            lg('>>> 等待你输入验证码（Apple 推送可能延迟几分钟，这里会一直等）…')
            self.q.put(('login_2fa', holder))
            while not self.cancel_event.is_set():
                if holder['event'].wait(.2):
                    return holder.get('code')
            return None

        r = engine.wrapper_login(exe, user, pwd, on_2fa_needed=ask, on_log=lg,
                                 overall_timeout=1800, cancel=self.cancel_event)
        engine.check_cancel(self.cancel_event)
        if r['ok']:
            if r['twofa_prompted']:
                lg('登录成功（验证码已接受，token 已缓存）。', 'ok')
            else:
                lg('登录成功（本次 Apple 未要求验证码，token 已缓存）—— 设备已被信任，'
                   '后续重登通常不再需要 2FA。', 'ok')
            lg('接着到“解密服务”分区启动服务，通常等待 20–45 秒即可就绪。', 'ok')
        else:
            lg(f'登录未成功（退出码 {r["returncode"]}，是否提示 2FA={r["twofa_prompted"]}）。', 'err')
            hints = engine.classify_login_output(r['output'])
            for h in hints:
                lg('诊断提示：' + h.replace('**', ''), 'warn')
            tail = [l for l in r['output'].splitlines() if l.strip()][-8:]
            for l in tail:
                lg('    ' + l.strip()[:170])
            if r['twofa_prompted']:
                lg('已出现 2FA 提示但验证码未通过：可能已过期或输入有误，请重新登录。', 'warn')
            elif not hints:
                lg('未检测到 2FA 提示或成功标志，请检查上方日志及 Apple ID / 密码后重试。', 'warn')

    def _show_2fa_dialog(self, holder: dict):
        """2FA 提示出现后，在主窗口内联区显示验证码输入框（不自动超时）。

        说明：早期版本用独立顶层窗口（Toplevel），但在本机被 Windows 强制放到 (0,0)
        且被主窗完全遮盖，故改为内联面板 —— 更稳，也能同时看日志。
        """
        self._inline_2fa(holder)


    def _watch_stall(self, exe, accel_args):
        """guest 启动挂死看门狗。

        实测过一种情况：QEMU 起来了、端口也绑上了，但 guest 内核/init 根本没跑起来，
        日志停在 fw_cfg 那行之后一片空白，/status 永远无响应 —— 表现为"等好几分钟
        也没启动"。这里检测"长时间无任何输出且不就绪"就杀掉重启（最多 2 次）。
        """
        owned = self.wrapper_proc
        generation = self._service_generation
        for _ in range(24):                      # 最长观察 240 秒
            time.sleep(10)
            p = self.wrapper_proc
            if p is not owned or p is None or p.poll() is not None:
                return                           # 已退出，交给 _watch_exit 处理
            if engine.wrapper_status(self._wrapper_url, timeout=3).get('ok'):
                return                           # 已就绪
            idle = time.time() - self._last_out_ts
            if idle > 50 and self._boot_attempts < 2:
                self._boot_attempts += 1
                self.q.put(('log', (f'本地服务已 {int(idle)} 秒无输出且未响应状态检测，'
                                    f'正在自动重启（第 {self._boot_attempts}/2 次）…',
                                    'warn')))
                self.q.put(('status', (f'启动停滞，正在重试 {self._boot_attempts}/2', '#a06000')))
                try:
                    if generation != self._service_generation or self.wrapper_proc is not owned:return
                    self._stop_wrapper_sync(quiet=True,owned=owned)
                    engine.wait_port_free(12340, 15)
                except (OSError,RuntimeError,subprocess.SubprocessError) as exc:
                    self.q.put(('log',('停止本窗口服务失败：'+str(exc),'err')))
                    return
                time.sleep(2)
                self.q.put(('call', lambda: self._launch_wrapper(exe, accel_args, attempt=self._boot_attempts + 1,generation=generation)))
                return                           # 新实例会起新的看门狗
        self.q.put(('log', ('本地服务长时间未响应，请点击“停止本窗口服务”后重试，'
                            '并检查磁盘剩余空间和内存是否充足。', 'err')))

    def _launch_wrapper(self, exe, accel_args, attempt=1, generation=None):
        if (self._closing or generation is not None and generation != self._service_generation
                or self.wrapper_proc is not None and self.wrapper_proc.poll() is None):
            return
        args = [str(exe)] + list(accel_args)
        try:
            # ⚠️ 关键：**绝对不要用 stdout=PIPE**。
            # QEMU 用 `-serial stdio`，当 stdout 是管道而非真终端/文件时，
            # guest 会卡死在启动阶段（实测：qemu 只有 4 秒 CPU、工作集 76MB、
            # 端口却已 LISTEN、/status 永远无响应）；改成重定向到**文件**后
            # 30 秒内正常就绪（qemu 17 秒 CPU、554MB 工作集）。
            logdir = state_root() / 'logs'
            logdir.mkdir(parents=True,exist_ok=True)
            self._wrapper_logpath = logdir / f'wrapper-{time.time_ns()}.log'
            with self._wrapper_logpath.open('x',encoding='utf-8') as logfile:
                self.wrapper_proc = spawn_backend(
                    args,cwd=str(exe.parent),stdin=subprocess.DEVNULL,stdout=logfile,
                    stderr=subprocess.STDOUT,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            # 绑进 Job Object：本 GUI 一退出就自动连带杀掉 wrapper + qemu
            in_job = _assign_to_job(self.kill_job, self.wrapper_proc)
            self._job_owner = self.wrapper_proc if in_job else None
            self.log(f'已启动本地解密服务：{exe.name}'
                     + ('（已绑定本窗口生命周期，关闭窗口时将自动停止）' if in_job else ''), 'ok')
            self.log('服务正在后台初始化（通常需要 20–45 秒），期间状态暂未连接属正常现象。', 'dim')
            self._set_service_status('服务启动中…', '#a06000')
            self._update_actions()
            self._last_out_ts = time.time()
            threading.Thread(target=self._tail_wrapper_log,
                             args=(self._wrapper_logpath,self.wrapper_proc), daemon=True).start()
            threading.Thread(target=self._wait_ready, daemon=True).start()
            threading.Thread(target=self._watch_exit,
                             args=(exe, accel_args, attempt), daemon=True).start()
            threading.Thread(target=self._watch_stall,
                             args=(exe, accel_args), daemon=True).start()
        except Exception as e:
            self._set_service_status('服务启动失败', '#c00000')
            self.log(f'启动失败：{e}', 'err')

    def _watch_exit(self, exe, accel_args, attempt):
        """若启动器很快退出：
        - 是强制加速导致的 → **自动改用「自动」重试一次**（强制 whpx 而机器没开 WHPX 时，
          QEMU 直接失败退出，不会回退 TCG）
        - 否则给出明确原因
        """
        p = self.wrapper_proc
        generation = self._service_generation
        if not p:
            return
        try:
            rc = p.wait(timeout=6)
        except subprocess.TimeoutExpired:
            rc = p.wait()
            def report_exit():
                if self.wrapper_proc is p and generation == self._service_generation and not self._closing:
                    self._wrapper_online = False
                    self._set_service_status(f'服务已退出 · 返回码 {rc}', '#c00000')
                    self.log(f'本窗口的服务已退出（返回码 {rc}），可查看日志并重新启动。','err')
                    self._update_actions()
            self.q.put(('call',report_exit))
            return
        if self.wrapper_proc is not p or generation!=self._service_generation:
            return
        forced = bool(accel_args)
        if forced and attempt == 1:
            self.q.put(('log', (f'服务启动器在 6 秒内退出（返回码 {rc}），当前强制使用了 '
                                f'{" ".join(accel_args)}，本机可能未启用该加速方式。', 'warn')))
            self.q.put(('log', ('正在自动切换回“自动”模式并重试一次…', 'warn')))
            self.q.put(('status', ('强制加速不可用，正在自动重试…', '#a06000')))
            self.q.put(('call', lambda: self.var_accel.set('自动')))
            self.q.put(('call', lambda: self._launch_wrapper(exe, [], attempt=2,generation=generation)))
            return
        self.q.put(('log', (f'!! 解密服务启动器提前退出（返回码 {rc}），未能正常启动。', 'err')))
        self.q.put(('log', ('   请将“加速方式”设为“自动”，并查看上方日志排查原因。', 'warn')))
        self.q.put(('status', ('✘ 启动器已退出', '#c00000')))

    def _wait_ready(self):
        """后台轮询 /status，最多等 150 秒（guest 启动慢，不能一启动就判离线）。"""
        url = self._wrapper_url
        owned = self.wrapper_proc
        deadline = time.monotonic()+150
        while time.monotonic()<deadline:
            time.sleep(3)
            if self.wrapper_proc is not owned or owned is None or owned.poll() is not None:
                return                      # 启动器已退出，_watch_exit 会报明确原因
            st = engine.wrapper_status(url, timeout=4)
            if self.wrapper_proc is not owned or owned.poll() is not None:return
            if st.get('ok'):
                self.q.put(('wrapper_checked',(url,st,True)))
                return


        self.q.put(('status', ('✘ 启动超时未就绪', '#c00000')))
        self.q.put(('log', ('等待 150 秒仍无响应。请查看日志输出，并确认本机 12340 端口未被其他程序占用。', 'err')))

    def _tail_wrapper_log(self, path, owned):
        """尾随 wrapper 的日志文件（代替管道读取）。

        为什么不用 PIPE：见 _launch_wrapper 的注释 —— QEMU 的 `-serial stdio`
        在管道下会让 guest 启动卡死。
        """
        f = None
        for _ in range(60):                       # 最多等 30 秒等文件出现
            try:
                f = open(path, 'r', encoding='utf-8', errors='replace')
                break
            except Exception:
                time.sleep(0.5)
        if f is None:
            return
        try:
            while True:
                line = f.readline()
                if not line:
                    if self.wrapper_proc is not owned or owned.poll() is not None:
                        rest = f.read()           # 收尾：把剩余内容读完
                        for l in rest.splitlines():
                            if l.strip():
                                self.q.put(('log', ('  [wrapper] ' + l.rstrip(), None)))
                        return
                    time.sleep(0.3)
                    continue
                if line.strip():
                    self._last_out_ts = time.time()
                    self.q.put(('log', ('  [wrapper] ' + line.rstrip(), None)))
        except Exception:
            return
        finally:
            try:
                f.close()
            except Exception:
                pass

    def _stop_wrapper_sync(self, quiet=False,owned=None):
        p=owned if owned is not None else self.wrapper_proc
        if p is None:
            if not quiet:self.log('本窗口没有正在运行的服务。','dim')
            return
        job = self.kill_job if self._job_owner is p else None
        engine.stop_owned_process(p, job=job)
        if self.wrapper_proc is p:
            self.wrapper_proc = None
        if self._job_owner is p:
            self._job_owner = None
        if not quiet:self.q.put(('status',('服务已停止','#666666')))

    def _cleanup_stale_sync(self):
        return self._stop_wrapper_sync()


    # ------------------------------------------------------------- 任务
    def _need_target(self) -> Path | None:
        t = self.var_target.get().strip()
        if not t:
            messagebox.showwarning('未选择目标', '请先选择包含 .movpkg / .m4p 的专辑目录。')
            return None
        p = Path(t)
        return p.absolute()


    def do_selftest(self):
        opt = self._ui_into_opt()
        target = self.var_target.get().strip()

        def job(lg: QueueLog):
            pkgs = engine.collect_packages(target) if target else []
            result = engine.selftest(pkgs[0] if pkgs else None, log=lg)
            lg.q.put(('selftest_result', result))
            if not all(check.get('ok') for check in result.get('checks', [])):
                raise ValueError('环境检查未全部通过，请先处理日志中标记的问题。')
        self.run_bg(job, 'selftest')






def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description=APP_TITLE)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--smoke',action='store_true',help='构建主窗后退出')
    mode.add_argument('--uitest',metavar='PATH',help='在指定测试媒体上检查桌面扫描')
    args = parser.parse_args()
    smoke, target = args.smoke, args.uitest
    uitest = target is not None
    if uitest and (not target or not Path(target).exists()):
        parser.error('指定的桌面检查路径不存在')


    _enable_dpi_awareness()
    root = Tk()
    app = App(root)
    # 开发/自动化用：设了 MOVPKG_GUI_AUTOSTART=1 就自动点一次「启动 wrapper」
    if smoke or uitest:
        pass
    elif os.environ.get('MOVPKG_GUI_AUTOSTART') == '1':
        root.after(800, app.start_wrapper)
    else:
        root.after(1000, app._prewarm)      # 正常启动：自动预热，把冷启动时间藏起来

    if smoke:
        root.update_idletasks()
        root.update()
        root.after(400, root.destroy)
        root.mainloop()
        print('SMOKE_OK')
        return 0

    if uitest:
        # 自动化 UI 测试：跑一次真实「探测结构」任务，验证 后台线程 -> 队列 -> 进度/表格 链路
        app.var_target.set(target)
        app.var_out.set(str(state_root()/'uitest-output'))
        root.update_idletasks()

        passed = False

        def kick():
            print('UITEST: 启动探测任务…', flush=True)
            app.do_probe()

        def check():
            nonlocal passed
            rows = app.tree.get_children()
            if not app.busy and rows and app._steps.get('probe') == '完成':
                passed = True
                print(f'UITEST: 表格行数 = {len(rows)}', flush=True)
                for iid in rows[:3]:
                    print('UITEST ROW:', list(app.tree.item(iid, 'values')), flush=True)
                print('UITEST_OK', flush=True)
                root.destroy()
                return
            if not app.busy:
                print('UITEST: 探测未完成或缺少结果', flush=True)
                root.destroy()
                return
            root.after(500, check)

        root.after(500, kick)
        root.after(1500, check)
        root.mainloop()
        return 0 if passed else 1

    root.mainloop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
