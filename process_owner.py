"""Stop only a Windows service tree owned by this caller and await its exit."""
import ctypes
from ctypes import wintypes as w
import os
import subprocess
import time
from contextlib import ExitStack


class _Entry(ctypes.Structure):
    _fields_ = [('size', w.DWORD), ('usage', w.DWORD), ('pid', w.DWORD),
                ('heap', ctypes.c_size_t), ('module', w.DWORD), ('threads', w.DWORD),
                ('parent', w.DWORD), ('priority', w.LONG), ('flags', w.DWORD),
                ('name', w.WCHAR * 260)]


class _Accounting(ctypes.Structure):
    _fields_ = [('times', ctypes.c_longlong * 4), ('faults', w.DWORD),
                ('total', w.DWORD), ('active', w.DWORD), ('terminated', w.DWORD)]


def _kernel():
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    for name, result, args in (
        ('CreateToolhelp32Snapshot', w.HANDLE, (w.DWORD, w.DWORD)),
        ('Process32FirstW', w.BOOL, (w.HANDLE, ctypes.POINTER(_Entry))),
        ('Process32NextW', w.BOOL, (w.HANDLE, ctypes.POINTER(_Entry))),
        ('OpenProcess', w.HANDLE, (w.DWORD, w.BOOL, w.DWORD)),
        ('GetProcessTimes', w.BOOL, (w.HANDLE,) + (ctypes.POINTER(w.FILETIME),) * 4),
        ('WaitForSingleObject', w.DWORD, (w.HANDLE, w.DWORD)),
        ('CloseHandle', w.BOOL, (w.HANDLE,)),
        ('TerminateJobObject', w.BOOL, (w.HANDLE, w.UINT)),
        ('QueryInformationJobObject', w.BOOL, (w.HANDLE, w.INT, ctypes.c_void_p, w.DWORD, ctypes.c_void_p)),
    ):
        fn = getattr(k, name)
        fn.restype, fn.argtypes = result, args
    return k


def _snapshot(k):
    handle = k.CreateToolhelp32Snapshot(2, 0)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    parents = {}
    try:
        entry = _Entry()
        entry.size = ctypes.sizeof(entry)
        more = k.Process32FirstW(handle, ctypes.byref(entry))
        while more:
            parents[entry.pid] = entry.parent
            more = k.Process32NextW(handle, ctypes.byref(entry))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k.CloseHandle(handle)
    return parents


def _created(k, handle):
    times = [w.FILETIME() for _ in range(4)]
    if not k.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
        raise ctypes.WinError(ctypes.get_last_error())
    return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime


def _descendants(k, proc, stack):
    parents = _snapshot(k)
    handles = {}
    pending = [(proc.pid, _created(k, int(proc._handle)))]
    while pending:
        parent, started = pending.pop()
        for pid, ppid in parents.items():
            if ppid != parent or pid in handles or pid == proc.pid:
                continue
            handle = k.OpenProcess(0x101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
            if not handle:
                if ctypes.get_last_error() == 87:  # already gone
                    continue
                raise ctypes.WinError(ctypes.get_last_error())
            stack.callback(k.CloseHandle, handle)
            created = _created(k, handle)
            if created >= started:
                handles[pid] = handle
                pending.append((pid, created))
    return handles


def stop_tree(proc, job=None, timeout=15):
    if os.name != 'nt':
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=timeout)
        return
    k = _kernel()
    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        children = _descendants(k, proc, stack)
        if job:
            if not k.TerminateJobObject(job, 1):
                raise ctypes.WinError(ctypes.get_last_error())
        elif proc.poll() is None:
            cmd = [os.path.join(os.environ['SystemRoot'], 'System32', 'taskkill.exe'),
                   '/PID', str(proc.pid), '/T', '/F']
            run = subprocess.run(cmd, capture_output=True, timeout=timeout,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
            if run.returncode and proc.poll() is None:
                raise RuntimeError('无法停止本次服务进程树：' + str(proc.pid))
        proc.wait(timeout=max(0.01, deadline - time.monotonic()))
        for handle in children.values():
            remaining = max(0, int((deadline - time.monotonic()) * 1000))
            rc = k.WaitForSingleObject(handle, remaining)
            if rc == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
            if rc != 0:
                raise TimeoutError('等待本次服务的子进程退出超时')
        accounting = _Accounting()
        while True:
            if job and not k.QueryInformationJobObject(job, 1, ctypes.byref(accounting),
                                                        ctypes.sizeof(accounting), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if not accounting.active and (not children or children.keys().isdisjoint(_snapshot(k))):
                return
            if time.monotonic() >= deadline:
                raise TimeoutError('本次服务进程树尚未完全退出')
            time.sleep(0.05)


class _UnicodeString(ctypes.Structure):
    _fields_ = [('length', w.USHORT), ('capacity', w.USHORT), ('text', w.LPWSTR)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [('length', w.ULONG), ('root', w.HANDLE), ('name', ctypes.POINTER(_UnicodeString)),
                ('flags', w.ULONG), ('security', ctypes.c_void_p), ('qos', ctypes.c_void_p)]


def _unicode_string(value):
    buffer = ctypes.create_unicode_buffer(value)
    length = len(value.encode('utf-16-le'))
    return _UnicodeString(length, length+2, ctypes.cast(buffer,w.LPWSTR))


def _temporary_drive(directory, kernel):
    """Create a temporary DOS object in this logon session. No permanent mount or files."""
    create = ctypes.WinDLL('ntdll').NtCreateSymbolicLinkObject
    create.argtypes = (ctypes.POINTER(w.HANDLE), w.ULONG, ctypes.POINTER(_ObjectAttributes),
                       ctypes.POINTER(_UnicodeString))
    create.restype = w.LONG
    path = str(directory)
    if path.startswith('\\\\'):
        path = 'UNC\\' + path[2:]
    target = _unicode_string('\\??\\' + path)
    kernel.GetLogicalDrives.restype = w.DWORD
    kernel.QueryDosDeviceW.argtypes = (w.LPCWSTR, w.LPWSTR, w.DWORD)
    existing = ctypes.create_unicode_buffer(32768)
    taken = kernel.GetLogicalDrives()
    for index in range(25, 2, -1):
        drive = chr(ord('A') + index) + ':'
        if taken & (1 << index) or kernel.QueryDosDeviceW(drive,existing,len(existing)):
            continue
        if ctypes.get_last_error() != 2:  # Only use a name proven absent.
            continue
        name = _unicode_string('\\??\\' + drive)
        # CASE_INSENSITIVE | INHERIT. Never request OPENIF or PERMANENT.
        attr = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes),None,ctypes.pointer(name),
                                 0x42,None,None)
        handle = w.HANDLE()
        status = create(ctypes.byref(handle),1,ctypes.byref(attr),ctypes.byref(target))
        if status == 0:
            return drive, handle
        if status & 0xffffffff != 0xc0000035:  # A concurrent allocator won this name.
            raise OSError(f'无法创建后端的临时英文路径（NTSTATUS {status & 0xffffffff:#x}）。请将后端放在英文路径。')
    raise OSError('没有空闲盘符可供后端临时使用。请将后端放在英文路径。')


def spawn_backend(args, *, cwd, **options):
    """The external Windows launcher needs an ASCII spelling for its own files."""
    from pathlib import Path
    directory = Path(cwd).resolve()
    if os.name != 'nt' or str(directory).isascii():
        return subprocess.Popen(args,cwd=cwd,**options)
    kernel = _kernel()
    drive, handle = _temporary_drive(directory,kernel)
    try:
        mapped = Path(drive + '\\') / Path(args[0]).name
        if not os.path.samefile(mapped, directory / mapped.name):
            raise OSError('临时英文路径没有指向所选的后端程序。')
        # Keep the name until the launcher exits, even if the GUI exits first.
        # Windows removes the object automatically when its last handle closes.
        startup = subprocess.STARTUPINFO(lpAttributeList={'handle_list':[int(handle.value)]})
        return subprocess.Popen([str(mapped),*args[1:]],cwd=mapped.parent,
                                startupinfo=startup,close_fds=True,**options)
    finally:
        kernel.CloseHandle(handle)

