"""Boot the local backend runtime with a new account-free disk, query public status, stop the owned tree."""
import ctypes
from ctypes import wintypes
import hashlib,json,os,socket,subprocess,sys,time,urllib.request,urllib.error
from pathlib import Path
import argparse
import shutil
PROJECT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(PROJECT))

def inventory():
    class Process(ctypes.Structure):
        _fields_=[('dwSize',wintypes.DWORD),('cntUsage',wintypes.DWORD),('th32ProcessID',wintypes.DWORD),('th32DefaultHeapID',ctypes.c_size_t),('th32ModuleID',wintypes.DWORD),('cntThreads',wintypes.DWORD),('th32ParentProcessID',wintypes.DWORD),('pcPriClassBase',wintypes.LONG),('dwFlags',wintypes.DWORD),('szExeFile',wintypes.WCHAR*260)]
    k=ctypes.WinDLL('kernel32',use_last_error=True)
    k.CreateToolhelp32Snapshot.argtypes=(wintypes.DWORD,wintypes.DWORD)
    k.CreateToolhelp32Snapshot.restype=wintypes.HANDLE
    k.Process32FirstW.argtypes=k.Process32NextW.argtypes=(wintypes.HANDLE,ctypes.POINTER(Process))
    k.CloseHandle.argtypes=(wintypes.HANDLE,)
    h=k.CreateToolhelp32Snapshot(2,0);entry=Process();entry.dwSize=ctypes.sizeof(entry);procs={}
    try:
        more=k.Process32FirstW(h,ctypes.byref(entry))
        while more:
            procs[entry.th32ProcessID]=(entry.th32ParentProcessID,entry.szExeFile)
            more=k.Process32NextW(h,ctypes.byref(entry))
    finally:k.CloseHandle(h)
    return procs

def get_status(url):
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url+'/status',timeout=2) as response:
        packet=json.loads(response.read(65536))
        data=packet.get('data') or {}
        return dict(http=response.status,code=packet.get('code'),regions=len(data.get('regions') or []) if isinstance(data,dict) else None)

def run(root,runtime,number):
    ROOT,RUNTIME=root,runtime
    exe=RUNTIME/'wrapper-lite-qemu.exe';qemu=RUNTIME/'qemu/bin/qemu-system-x86_64.exe'
    assert exe.is_file() and qemu.is_file(),(exe.exists(),qemu.exists())
    disk=RUNTIME/'qemu/data.img'
    if not disk.exists():
        with disk.open('xb') as f:f.truncate(64*1024*1024)
    with socket.socket() as reservation:
        reservation.bind(('127.0.0.1',0));port=reservation.getsockname()[1]
    url='http://127.0.0.1:'+str(port)
    data=dict(runtime_files=sum(p.is_file() for p in (RUNTIME/'qemu/bin').rglob('*')),port=port,account='empty test disk',status=None,children={},observations=[],attempt=number)
    report=ROOT/f'boot-{number}.json'
    logpath=ROOT/f'boot-{number}.log'
    env={k:os.environ[k] for k in ('SystemRoot','SystemDrive','WINDIR','COMSPEC','NUMBER_OF_PROCESSORS','PROCESSOR_ARCHITECTURE') if k in os.environ}
    env.update(PATH=str(qemu.parent)+';'+str(Path(os.environ['SystemRoot'])/'System32')+';'+os.environ['SystemRoot'],TEMP=str(ROOT),TMP=str(ROOT))
    since=time.monotonic();owned_job=gui._create_kill_on_close_job()
    with logpath.open('xb',buffering=0) as logfile:
        cmd=[str(exe),'--host','127.0.0.1','--host-port',str(port),'--guest-port','12340','--accel','tcg']
        from process_owner import spawn_backend
        proc=spawn_backend(cmd,cwd=RUNTIME,env=env,stdin=subprocess.DEVNULL,stdout=logfile,stderr=subprocess.STDOUT,creationflags=subprocess.CREATE_NO_WINDOW)
        data['launcher_pid']=proc.pid
        data['temporary_backend_drive']=Path(proc.args[0]).drive if Path(proc.args[0]).drive.casefold()!=exe.drive.casefold() else None
        data['assigned_job']=bool(owned_job and gui._assign_to_job(owned_job,proc))
        try:
            while time.monotonic()-since<170 and proc.poll() is None:
                for pid,(ppid,name) in inventory().items():
                    if ppid==proc.pid and name.casefold()=='qemu-system-x86_64.exe':
                        data['children'][str(pid)]=name
                try:
                    response=get_status(url)
                    data['status']=response
                    data['time_to_status_s']=round(time.monotonic()-since,2)
                    break
                except Exception as exc:
                    category=type(exc).__name__
                    if category not in data['observations']:data['observations'].append(category)
                time.sleep(.7)
            if data['status']:
                data['second_status']=get_status(url)
                status=E.wrapper_status(url,timeout=2)
                data['application']={k:status[k] for k in ('reachable','ok','ready','regions')}
                cli=subprocess.run([sys.executable,'-B',str(PROJECT/'decrypt_movpkg.py'),'service-status',
                                    '--wrapper',url,'--timeout','2'],capture_output=True,timeout=8)
                data['cli_exit']=cli.returncode
            data['launcher_return_before_stop']=proc.poll()
            data['elapsed_s']=round(time.monotonic()-since,2)
        finally:
            if proc.poll() is None:E.stop_owned_process(proc)
            if owned_job:
                k=ctypes.WinDLL('kernel32')
                k.CloseHandle.argtypes=[wintypes.HANDLE]
                k.CloseHandle(owned_job)
            time.sleep(.6)
            processes=inventory()
            data['children_remaining']=[pid for pid,name in data['children'].items() if int(pid) in processes and processes[int(pid)][1]==name]
            sock=socket.socket();sock.settimeout(.3)
            data['listener_remaining']=sock.connect_ex(('127.0.0.1',port))==0
            sock.close()
            data['launcher_return_after_stop']=proc.poll()
            data['alias_released']=not data['temporary_backend_drive'] or not Path(proc.args[0]).exists()
            atomic_json(report,data)
    print(json.dumps(data,ensure_ascii=False),flush=True)
    return (data['assigned_job'] and data['alias_released'] and bool(data['children']) and not data['children_remaining']
            and not data['listener_remaining'] and data['launcher_return_after_stop'] is not None
            and data['status']==data.get('second_status')==dict(http=200,code=0,regions=0)
            and data.get('application')==dict(reachable=True,ok=True,ready=False,regions=[])
            and data.get('cli_exit')==2)


def desktop_lifecycle(root,runtime):
    from tkinter import Tk
    with socket.socket() as guard:
        try:guard.bind(('127.0.0.1',12340))
        except OSError as exc:
            raise RuntimeError('本机桌面服务端口已占用，保留现有实例。') from exc
    window=Tk()
    window.withdraw()
    app=gui.App(window)
    result={'account':'private empty disk','child_program':'qemu-system-x86_64.exe'}
    ticks=[]
    since=time.monotonic()
    def wait(condition,seconds):
        until=time.monotonic()+seconds
        while time.monotonic()<until:
            window.update()
            if condition():return
            time.sleep(.025)
        raise RuntimeError('桌面后端状态等待超时：'+str(app.lbl_status['text'])+' '+str(app._logs[-5:]))
    def pulse():
        ticks.append(time.monotonic())
        window.after(150,pulse)
    proc=None
    try:
        app.var_wdir.set(str(runtime))
        app.var_wrapper.set('http://127.0.0.1:12340')
        app.var_prewarm.set(False)
        app.var_accel.set('tcg')
        window.after(150,pulse)
        start=next(b for b in app._service_buttons if b['text']=='启动服务')
        start.invoke()
        wait(lambda:app.wrapper_proc is not None,15)
        proc=app.wrapper_proc
        wait(lambda:'尚无可用账号地区' in str(app.lbl_status['text']),150)
        result['time_to_status_s']=round(time.monotonic()-since,2)
        result['heartbeat_count']=len(ticks)
        result['label']=str(app.lbl_status['text'])
        result['qemu_pids']=[pid for pid,(ppid,name) in inventory().items()
                             if ppid==proc.pid and name.casefold()=='qemu-system-x86_64.exe']
        assert result['qemu_pids'] and len(ticks)>5
        assert not app._wrapper_online and 'disabled' not in app.btn_stop_service.state()
        app.btn_stop_service.invoke()
        wait(lambda:not app.busy and app.wrapper_proc is None,25)
        assert 'disabled' in app.btn_stop_service.state()
        result['launcher_exited']=proc.poll() is not None
        remaining=inventory()
        result['qemu_remaining']=[pid for pid in result['qemu_pids'] if pid in remaining
                                   and remaining[pid][1].casefold()=='qemu-system-x86_64.exe']
        with socket.socket() as sock:
            sock.settimeout(.4)
            result['listener_remaining']=sock.connect_ex(('127.0.0.1',12340))==0
        result['ok']=result['launcher_exited'] and not result['qemu_remaining'] and not result['listener_remaining']
        if not result['ok']:raise AssertionError(result)
    finally:
        if app.wrapper_proc and app.wrapper_proc.poll() is None:
            app._stop_wrapper_sync(quiet=True)
        window.destroy()
        atomic_json(root/'desktop.json',result)
    print(json.dumps(result,ensure_ascii=False),flush=True)
    return result['ok']


def main():
    parser=argparse.ArgumentParser(description='在全新目录启动无账号的 QEMU 后端并核对退出。')
    parser.add_argument('--runtime',type=Path,required=True,help='已安装的 wrapper-lite 程序目录')
    parser.add_argument('--work',type=Path,required=True,help='尚不存在的隔离目录')
    parser.add_argument('--boots',type=int,choices=(1,2),default=2)
    parser.add_argument('--mke2fs',type=Path,help='可选的 ext4 格式化工具，只用于新建的测试文件')
    parser.add_argument('--desktop',action='store_true',help='另用真实桌面启动和停止一次，要求本机 12340 空闲')
    a=parser.parse_args()
    root=a.work.resolve()
    if root.is_relative_to(PROJECT) or PROJECT.is_relative_to(root):raise ValueError('请使用项目外的新目录。')
    root.mkdir(parents=True,exist_ok=False)
    (root/'temp').mkdir()
    os.environ.update(MOVPKG_STATE_DIR=str(root/'state'),TEMP=str(root/'temp'),TMP=str(root/'temp'))
    runtime=root/'runtime'
    guest=runtime/'qemu'
    guest.mkdir(parents=True)
    files=['wrapper-lite-qemu.exe','qemu/vmlinuz-lite-qemu','qemu/lite-initramfs.cpio.gz']
    for relative in files:shutil.copyfile(a.runtime/relative,runtime/relative)
    shutil.copytree(a.runtime/'qemu/bin',guest/'bin')
    with (guest/'data.img').open('xb') as disk:disk.truncate(64*1024*1024)
    if a.mke2fs:
        env=os.environ.copy()
        config=a.mke2fs.with_name('mke2fs.conf')
        if config.is_file():env['MKE2FS_CONFIG']=str(config)
        subprocess.run([str(a.mke2fs),'-q','-t','ext4','-F',str(guest/'data.img')],check=True,timeout=30,env=env)
    global E,gui,atomic_json
    import decrypt_movpkg as E
    import gui
    from file_state import atomic_json
    successes=[run(root,runtime,n) for n in range(1,a.boots+1)]
    if a.desktop:successes.append(desktop_lifecycle(root,runtime))
    return 0 if all(successes) else 1


if __name__=='__main__':
    raise SystemExit(main())
