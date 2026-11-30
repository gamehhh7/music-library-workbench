"""桌面界面的布局；业务操作由 App / TaskUI 提供。"""
from tkinter import StringVar, BooleanVar, IntVar, ttk
from tkinter.scrolledtext import ScrolledText


def build(app):
    root = app.root
    root.report_callback_exception = app._callback_error
    pad = dict(padx=12, pady=4)

    # 顶栏：标题 + 简明定位 + 解密服务快捷状态指示
    header = ttk.Frame(root)
    header.pack(fill='x', padx=14, pady=(10, 4))
    title_box = ttk.Frame(header)
    title_box.pack(side='left', fill='x', expand=True)
    ttk.Label(title_box, text='Apple Music 离线音乐管理', style='Title.TLabel').pack(anchor='w')
    ttk.Label(
        title_box,
        text='支持 MOVPKG 离线包与 M4P 曲目 · 校验导出无损 ALAC · 仅导出音频不改动 Apple Music 资料库',
        style='Muted.TLabel',
    ).pack(anchor='w', pady=(1, 0))
    service_badge = ttk.Frame(header)
    service_badge.pack(side='right', anchor='e')
    ttk.Label(service_badge, text='解密服务：', style='Muted.TLabel').pack(side='left')
    app.lbl_top_status = ttk.Label(service_badge, text='尚未检测', style='H.TLabel')
    app.lbl_top_status.pack(side='left')

    # 顶部三页签：输入与输出 / 解密服务 / 处理选项
    tabs = app.tabs = ttk.Notebook(root)
    tabs.pack(fill='x', **pad)
    inputs, service, options = [ttk.Frame(tabs, padding=(12, 8)) for _ in range(3)]
    for frame, text in [(inputs, '输入与输出'), (service, '解密服务'), (options, '处理选项')]:
        tabs.add(frame, text=text)

    # --- 页签 1：输入与输出 ---
    inputs.columnconfigure(1, weight=1)
    app.var_target = StringVar()
    app.var_out = StringVar()
    app._path_controls = []
    for row, label, variable in [(0, '离线包 / 源目录', app.var_target), (1, '音频输出目录', app.var_out)]:
        ttk.Label(inputs, text=label).grid(row=row, column=0, sticky='w', padx=(0, 10), pady=4)
        entry = ttk.Entry(inputs, textvariable=variable)
        entry.grid(row=row, column=1, sticky='ew', pady=4)
        app._path_controls.append(entry)
    for row, col, label, callback in (
        (0, 2, '选择文件夹…', app.pick_dir),
        (0, 3, '选择单曲包…', app.pick_pkg),
        (1, 2, '选择输出目录…', app.pick_out),
    ):
        button = ttk.Button(inputs, text=label, command=callback)
        button.grid(row=row, column=col, padx=(6, 0), sticky='ew')
        app._path_controls.append(button)
    app.btn_scan = ttk.Button(inputs, text='扫描离线包', command=app.scan, style='Accent.TButton')
    app.btn_scan.grid(row=1, column=3, padx=(6, 0), sticky='ew')

    # --- 页签 2：解密服务 ---
    service.columnconfigure(1, weight=1)
    service.columnconfigure(3, weight=1)
    app.var_wrapper = StringVar()
    app.var_wdir = StringVar()
    ttk.Label(service, text='服务地址').grid(row=0, column=0, padx=(0, 10), sticky='w')
    ttk.Entry(service, textvariable=app.var_wrapper).grid(row=0, column=1, sticky='ew')
    app.btn_status = ttk.Button(service, text='刷新状态', command=app._check_wrapper)
    app.btn_status.grid(row=0, column=2, padx=8)
    app.lbl_status = ttk.Label(service, text='尚未检测', style='H.TLabel')
    app.lbl_status.grid(row=0, column=3, sticky='w')

    ttk.Label(service, text='程序目录').grid(row=1, column=0, padx=(0, 10), sticky='w', pady=5)
    ttk.Entry(service, textvariable=app.var_wdir).grid(row=1, column=1, sticky='ew')
    ttk.Button(service, text='选择目录…', command=app.pick_wdir).grid(row=1, column=2, padx=8)
    ttk.Label(
        service,
        text='仅导出受保护 MOVPKG / M4P 时需要；核对或合并已有音频时无需启动。',
        style='Muted.TLabel',
    ).grid(row=1, column=3, sticky='w')

    buttons = ttk.Frame(service)
    buttons.grid(row=2, column=0, columnspan=4, sticky='w', pady=(4, 2))
    app._service_buttons = []
    for text, command in [
        ('登录 Apple 账号…', app.do_login),
        ('启动服务', app.start_wrapper),
        ('停止本窗口服务', app.stop_wrapper),
    ]:
        button = ttk.Button(buttons, text=text, command=command)
        button.pack(side='left', padx=(0, 8))
        app._service_buttons.append(button)
    app.btn_stop_service = app._service_buttons[-1]

    checks = ttk.Frame(service)
    checks.grid(row=3, column=0, columnspan=4, sticky='w', pady=3)
    for text, variable in [('退出时停止本窗口服务', app.var_kill_on_exit), ('打开软件时自动预热服务', app.var_prewarm)]:
        ttk.Checkbutton(checks, text=text, variable=variable).pack(side='left', padx=(0, 14))

    ttk.Label(service, text='加速方式').grid(row=4, column=0, padx=(0, 10), sticky='w', pady=(2, 0))
    app.var_accel = StringVar(value=app._accel_label(app.opt.wrapper_accel))
    ttk.Combobox(service, textvariable=app.var_accel, values=['自动', 'whpx', 'tcg'], state='readonly', width=10).grid(
        row=4, column=1, sticky='w'
    )
    ttk.Label(
        service,
        text='推荐保持“自动”（WHPX 不可用时自动回退 TCG）；首次启动通常需要 20–45 秒。',
        style='Muted.TLabel',
    ).grid(row=4, column=2, columnspan=2, sticky='w')

    # --- 页签 3：处理选项 ---
    app.var_auto = BooleanVar(value=app.opt.auto_album)
    app.var_album = StringVar(value=app.opt.album_id)
    app.var_country = StringVar(value=app.opt.country)
    app.var_cover = BooleanVar(value=app.opt.cover)
    app.var_csize = IntVar(value=app.opt.cover_size)
    app.var_verify = BooleanVar(value=app.opt.verify)
    app.var_skip = BooleanVar(value=app.opt.skip_existing)
    app.var_jobs = IntVar(value=app.opt.jobs)
    app.var_frags = StringVar(value='')
    organize = {'off': '不分类（直接保存）', 'album': '按专辑名', 'artist_album': '按 艺人/专辑'}
    app.var_organize = StringVar(value=organize.get(app.opt.organize, '按专辑名'))
    for col in range(5):
        options.columnconfigure(col, weight=1)
    ttk.Checkbutton(options, text='自动识别专辑信息', variable=app.var_auto).grid(row=0, column=0, sticky='w')
    ttk.Label(options, text='手动专辑 ID（可选）').grid(row=0, column=1, sticky='e', padx=(0, 6))
    ttk.Entry(options, textvariable=app.var_album, width=14).grid(row=0, column=2, sticky='w')
    ttk.Label(options, text='目录地区').grid(row=0, column=3, sticky='e', padx=(0, 6))
    ttk.Combobox(
        options, textvariable=app.var_country, values=['jp', 'us', 'hk', 'tw', 'cn', 'gb', 'de'], state='readonly', width=6
    ).grid(row=0, column=4, sticky='w')

    ttk.Checkbutton(options, text='嵌入专辑封面', variable=app.var_cover).grid(row=1, column=0, sticky='w', pady=4)
    ttk.Label(options, text='封面边长（像素）').grid(row=1, column=1, sticky='e', padx=(0, 6))
    ttk.Spinbox(options, from_=100, to=3000, increment=100, textvariable=app.var_csize, width=8).grid(row=1, column=2, sticky='w')
    ttk.Checkbutton(options, text='写标签后复验音频（推荐开启，合并必需）', variable=app.var_verify).grid(
        row=1, column=3, columnspan=2, sticky='w'
    )

    ttk.Checkbutton(options, text='跳过已校验成品', variable=app.var_skip).grid(row=2, column=0, sticky='w')
    ttk.Label(options, text='并发任务数').grid(row=2, column=1, sticky='e', padx=(0, 6))
    ttk.Spinbox(options, from_=1, to=8, textvariable=app.var_jobs, width=8).grid(row=2, column=2, sticky='w')
    ttk.Label(options, text='调试分片上限（留空=完整）').grid(row=2, column=3, sticky='e', padx=(0, 6))
    ttk.Entry(options, textvariable=app.var_frags, width=7).grid(row=2, column=4, sticky='w')

    ttk.Label(options, text='目录组织方式').grid(row=3, column=0, sticky='w', pady=4)
    ttk.Combobox(options, textvariable=app.var_organize, values=list(organize.values()), state='readonly', width=24).grid(
        row=3, column=1, columnspan=2, sticky='w'
    )
    app._build_extra_options(options, inputs)

    # 操作区：按“主流程”和“辅助工具”清晰分组
    tasks = ttk.Frame(root)
    tasks.pack(fill='x', padx=12, pady=(4, 2))
    primary = ttk.Frame(tasks)
    primary.pack(fill='x')
    secondary = ttk.Frame(tasks)
    secondary.pack(fill='x', pady=(5, 0))

    ttk.Label(primary, text='导出流程：', style='Muted.TLabel').pack(side='left', padx=(0, 4))
    for name, text, command, style_name in [
        ('btn_selftest', '① 检查运行环境', app.do_selftest, 'TButton'),
        ('btn_probe', '② 深度检查离线包', app.do_probe, 'TButton'),
        ('btn_test', '③ 抽检解密', app.do_testkey, 'TButton'),
        ('btn_go', '④ 开始导出音频', app.do_decrypt, 'Accent.TButton'),
    ]:
        button = ttk.Button(primary, text=text, command=command, style=style_name)
        button.pack(side='left', padx=(0, 6))
        setattr(app, name, button)

    ttk.Label(secondary, text='常用工具：', style='Muted.TLabel').pack(side='left', padx=(0, 4))
    app.btn_verifyall = ttk.Button(secondary, text='校验输出音频库', command=app.do_verify_all)
    app._build_task_buttons(secondary, cancel_parent=primary)
    app.btn_verifyall.pack(side='left', padx=(0, 6))
    app.btn_open_out = ttk.Button(secondary, text='打开输出文件夹', command=app.open_out)
    app.btn_open_out.pack(side='left', padx=(0, 6))
    ttk.Separator(secondary, orient='vertical').pack(side='left', fill='y', padx=6, pady=2)
    app.btn_merge = ttk.Button(secondary, text='合并到 Apple Music…', command=app.open_library_bridge)
    app.btn_merge.pack(side='left')

    # 进度条与当前指引
    prog = ttk.Frame(root)
    prog.pack(fill='x', padx=14, pady=(4, 4))
    app.pb = ttk.Progressbar(prog, length=220, mode='determinate')
    app.pb.pack(side='left')
    app.lbl_pb = ttk.Label(prog, text='选择源目录并扫描后，可先点“预览输出”核对路径，再点“开始导出音频”。', anchor='w')
    app.lbl_pb.pack(side='left', fill='x', expand=True, padx=10)

    # 主工作区：上窗格在“曲目列表”和“内联输入/预览/报告”之间切换，下窗格日志始终保持可见
    panes = ttk.Panedwindow(root, orient='vertical')
    panes.pack(fill='both', expand=True, padx=12, pady=(2, 4))
    workspace = ttk.Frame(panes)
    listing = ttk.LabelFrame(workspace, text='曲目列表 · 勾选需要处理的离线包（双击已导出项可打开位置，右键可单曲操作）', padding=6)
    listing.pack(fill='both', expand=True)
    app.f_workspace = workspace
    app.f_list = listing
    app.f_in = ttk.LabelFrame(workspace, text='需要你的输入')
    app._in_body = None

    logs = ttk.LabelFrame(panes, text='运行日志与历史报告', padding=6)
    panes.add(workspace, weight=3)
    panes.add(logs, weight=2)

    cols = ('name', 'spec', 'dur', 'size', 'status', 'key', 'verify')
    app.tree = ttk.Treeview(listing, columns=cols, show='tree headings', height=6)
    app.tree.heading('#0', text='选择')
    app.tree.column('#0', width=48, stretch=False, anchor='center')
    for col, text, width in zip(
        cols,
        ['曲目 / 离线包', '音频规格', '时长', '源体积', '当前状态', '密钥来源', '音频复验'],
        [250, 175, 68, 78, 140, 155, 86],
    ):
        app.tree.heading(col, text=text, command=lambda c=col: app._sort_column(c))
        app.tree.column(col, width=width, minwidth=54, stretch=col in ('name', 'spec', 'status'))
    app._build_list_tools_without_before(listing)
    scroll = ttk.Scrollbar(listing, orient='vertical', command=app.tree.yview)
    horizontal = ttk.Scrollbar(listing, orient='horizontal', command=app.tree.xview)
    app.tree.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
    horizontal.pack(side='bottom', fill='x')
    scroll.pack(side='right', fill='y')
    app.tree.pack(fill='both', expand=True)
    for tag, color in [('ok', '#1f7a38'), ('bad', '#c02b2b'), ('run', '#1d5fa7')]:
        app.tree.tag_configure(tag, foreground=color)
    app.tree.bind('<Double-1>', app._row_double)

    app._build_log_tools(logs)
    app.txt = ScrolledText(
        logs,
        height=6,
        wrap='none',
        font=(app.font_ui, 9),
        background='#151b23',
        foreground='#d7dae0',
        insertbackground='#d7dae0',
    )
    app.txt.pack(fill='both', expand=True)
    for tag, color in [('err', '#ff7b72'), ('ok', '#7ee787'), ('warn', '#ffd866'), ('dim', '#a2adbc')]:
        app.txt.tag_configure(tag, foreground=color)

    app.status = ttk.Label(root, text='就绪 · 请先选择离线包所在的文件夹', relief='sunken', anchor='w', padding=(10, 4))
    app.status.pack(fill='x', side='bottom', before=panes)
    root.protocol('WM_DELETE_WINDOW', app._on_close)

    def fit_tab(event=None):
        selected = tabs.select()
        if selected:
            frame = tabs.nametowidget(selected)
            requested = frame.winfo_reqheight() + 4
            if str(tabs.cget('height')) != str(requested):
                tabs.configure(height=requested)

    def schedule_fit(event):
        root.after_idle(fit_tab)

    tabs.bind('<<NotebookTabChanged>>', schedule_fit)
    tabs.bind('<Configure>', schedule_fit)
    tabs.bind('<<ThemeChanged>>', schedule_fit)
    root.after_idle(fit_tab)
    app.var_target.trace_add('write', lambda *_: app._target_changed())
    app.var_out.trace_add('write', lambda *_: app._output_changed())
    app._update_actions()
