"""项目唯一的文件清理入口：强制 Windows 回收站，不提供永久删除后备路径。"""
from __future__ import annotations
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import tempfile
import threading
import uuid

_LOCK = threading.Lock()
from project_paths import state_root
AUDIT = state_root() / 'logs' / 'recycle-audit.jsonl'


class GUID(ctypes.Structure):
    _fields_ = [('Data1', wintypes.DWORD), ('Data2', wintypes.WORD), ('Data3', wintypes.WORD), ('Data4', ctypes.c_ubyte * 8)]
    @classmethod
    def parse(cls, text):
        return cls.from_buffer_copy(uuid.UUID(text).bytes_le)


def _method(pointer, index, *args):
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *args)(table[index])


def _check(hr, step):
    if hr < 0:
        raise OSError(f'{step}失败，HRESULT=0x{hr & 0xffffffff:08X}；文件保留，不会永久删除。')


def recycle_path(path, *, missing_ok=True):
    """使用 IFileOperation 的 RECYCLEONDELETE；错误时保留并抛出。"""
    path = Path(path).absolute()
    if not path.exists() and not path.is_symlink():
        if missing_ok:
            return
        raise FileNotFoundError(path)
    if path == Path(path.anchor) or '$recycle.bin' in {p.lower() for p in path.parts}:
        raise ValueError('禁止对磁盘根目录或回收站执行清理。')
    if os.name != 'nt':
        raise OSError('本项目只允许通过 Windows 回收站清理；当前文件已保留。')
    with _LOCK:
        ole = ctypes.OleDLL('ole32')
        shell = ctypes.WinDLL('shell32')
        ole.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole.CoInitializeEx.restype = ctypes.c_long
        hr = ole.CoInitializeEx(None, 2)
        initialized = hr >= 0
        # RPC_E_CHANGED_MODE：当前线程已初始化其他 COM apartment，仍可使用。
        if hr < 0 and (hr & 0xffffffff) != 0x80010106:
            _check(hr, '初始化回收站服务')
        operation = ctypes.c_void_p()
        item = ctypes.c_void_p()
        try:
            clsid = GUID.parse('3ad05575-8857-4850-9277-11b85bdb8e09')
            iid = GUID.parse('947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8')
            ole.CoCreateInstance.argtypes = [ctypes.POINTER(GUID), ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
            ole.CoCreateInstance.restype = ctypes.c_long
            _check(ole.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(operation)), '创建回收站操作')
            # FOFX_RECYCLEONDELETE | FOFX_EARLYFAILURE | FOF_ALLOWUNDO |
            # FOF_SILENT | FOF_NOCONFIRMATION | FOF_NOERRORUI。
            flags = 0x00080000 | 0x00100000 | 0x40 | 0x4 | 0x10 | 0x400
            _check(_method(operation, 5, wintypes.DWORD)(operation, flags), '设置仅回收模式')
            shell.SHCreateItemFromParsingName.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
            shell.SHCreateItemFromParsingName.restype = ctypes.c_long
            shell_iid = GUID.parse('43826d1e-e718-42ee-bc55-a1e261c37bfe')
            _check(shell.SHCreateItemFromParsingName(str(path), None, ctypes.byref(shell_iid), ctypes.byref(item)), '定位回收文件')
            _check(_method(operation, 18, ctypes.c_void_p, ctypes.c_void_p)(operation, item, None), '排队回收')
            _check(_method(operation, 21)(operation), '移入回收站')
            aborted = wintypes.BOOL()
            _check(_method(operation, 22, ctypes.POINTER(wintypes.BOOL))(operation, ctypes.byref(aborted)), '确认回收结果')
            if aborted.value or path.exists():
                raise OSError(f'未完成回收，已保留文件：{path}')
            try:
                AUDIT.parent.mkdir(parents=True, exist_ok=True)
                with AUDIT.open('a', encoding='utf-8') as f:
                    from datetime import datetime
                    f.write(json.dumps(dict(time=datetime.now().isoformat(), action='recycle', path=str(path)), ensure_ascii=False) + '\n')
            except OSError as exc:
                import warnings
                warnings.warn('文件已回收，审计日志写入失败：' + str(exc), RuntimeWarning)
        finally:
            if item.value:
                _method(item, 2)(item)
            if operation.value:
                _method(operation, 2)(operation)
            if initialized:
                ole.CoUninitialize()


class RecycleDirectory:
    """替代 TemporaryDirectory：退出时整个目录进回收站，不注册直接删除 finalizer。"""
    def __init__(self, suffix=None, prefix=None, dir=None, **kwargs):
        self.name = tempfile.mkdtemp(suffix=suffix or '', prefix=prefix or 'movpkg-', dir=dir)
    def __enter__(self):
        return self.name
    def cleanup(self):
        recycle_path(self.name)
    def __exit__(self, *args):
        try:self.cleanup()
        except OSError as exc:
            import warnings
            warnings.warn('操作结束，暂存目录保留待回收：'+self.name+' '+str(exc),RuntimeWarning)


def replace_with_backup(source, destination, previous):
    """Replace a live file in one Windows filesystem call and preserve its old bytes."""
    src, dst, backup = map(Path, (source, destination, previous))
    if backup.exists():
        raise FileExistsError(backup)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    fn = kernel.ReplaceFileW
    fn.argtypes = (wintypes.LPCWSTR,wintypes.LPCWSTR,wintypes.LPCWSTR,wintypes.DWORD,ctypes.c_void_p,ctypes.c_void_p)
    fn.restype = wintypes.BOOL
    if not fn(str(dst), str(src), str(backup), 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def replace_output(source, destination):
    """Publish in one switch. A recycling failure keeps the old version for later."""
    import warnings
    source, destination = Path(source), Path(destination)
    if not destination.exists():
        os.rename(source,destination)
        return
    previous = destination.with_name('.previous-' + uuid.uuid4().hex + '-' + destination.name)
    replace_with_backup(source,destination,previous)
    try:
        recycle_path(previous)
    except OSError as exc:
        warnings.warn('新文件已提交，旧版保留待回收：' + str(previous) + ' ' + str(exc), RuntimeWarning)
