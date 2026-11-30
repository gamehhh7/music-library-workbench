"""Durable JSON, Windows file integrity and process-wide operation locks."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import stat
import uuid
import warnings
from recycle_policy import recycle_path, replace_output


def identity(path):
    return os.path.normcase(str(Path(path).resolve()))


@contextmanager
def operation_lock(path, *, wait_ms=30000):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.ReleaseMutex.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    name = 'Local\\MovpkgMusic-' + hashlib.sha256(identity(path).encode('utf-8')).hexdigest()
    handle = kernel.CreateMutexW(None, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        status = kernel.WaitForSingleObject(handle, wait_ms)
        if status not in (0, 0x80):
            if status == 258:
                raise TimeoutError('另一个任务正在使用此目录或资料库：' + str(path))
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def read_guard(path, *, allow_rename=False):
    """Deny new writes while inspecting a stable live file. Share rename only for a switch."""
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateFileW.argtypes = (wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = k.CreateFileW(str(path), 0x80000000, 1 | (4 if allow_rename else 0), None, 3, 0x02000000, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        k.CloseHandle(handle)


def check_stop(cancel):
    if cancel is not None and cancel.is_set():
        from decrypt_movpkg import TaskCancelled
        raise TaskCancelled('操作已停止。')


def digest(path, cancel=None):
    sha = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024*1024), b''):
            check_stop(cancel)
            sha.update(chunk)
    return sha.hexdigest()


def package_digest(path, cancel=None):
    path = Path(path)
    def info(item):
        s = item.lstat()
        if getattr(s,'st_file_attributes',0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('源中含链接或重解析点，请核对源位置：' + str(item))
        return (s.st_size, s.st_mtime_ns, s.st_ino)
    initial = info(path)
    if path.is_file():
        result = digest(path,cancel)
        if info(path) != initial:
            raise ValueError('读取期间源文件发生变化。')
        return result
    sha = hashlib.sha256(b'movpkg-directory-v1\0')
    def visit(folder):
        before = info(folder)
        for item in sorted(folder.iterdir(),key=lambda p:(p.name.casefold(),p.name)):
            check_stop(cancel)
            stamp = info(item)
            rel = item.relative_to(path).as_posix().encode('utf-8')
            sha.update(len(rel).to_bytes(4,'big') + rel)
            if item.is_dir():
                sha.update(b'D')
                visit(item)
            elif item.is_file():
                sha.update(b'F' + bytes.fromhex(digest(item,cancel)))
                if info(item) != stamp:
                    raise ValueError('读取期间包内容发生变化：' + str(item))
            else:
                raise ValueError('无法识别的源包成员：' + str(item))
        if info(folder) != before:
            raise ValueError('读取期间目录发生变化：' + str(folder))
    visit(path)
    return sha.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def atomic_json(path, data, *, exclusive=False):
    path = Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp = path.with_name('.pending-' + uuid.uuid4().hex + '.json')
    try:
        with tmp.open('x',encoding='utf-8') as f:
            json.dump(data,f,ensure_ascii=False,indent=2,default=str)
            f.flush()
            os.fsync(f.fileno())
        if exclusive:
            os.rename(tmp,path)
        else:
            replace_output(tmp,path)
    finally:
        if tmp.exists():
            safe_to_recycle(tmp)


def ensure_separate(pkg, out):
    pkg, out = Path(pkg).resolve(), Path(out).resolve()
    if out == Path(out.anchor) or out == pkg.parent or out == pkg or out.is_relative_to(pkg) or any(p.suffix.casefold()=='.movpkg' for p in (out,*out.parents)):
        raise ValueError('输出目录不能位于源包中或指向盘符根目录：' + str(out))


def safe_to_recycle(path):
    try:
        recycle_path(path)
    except OSError as exc:
        warnings.warn('已保留待回收文件 ' + str(path) + '：' + str(exc), RuntimeWarning)


def assert_no_reparse(path):
    path = Path(path)
    def check(item):
        s = item.lstat()
        if getattr(s, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('源中含链接或重解析点，请核对源位置：' + str(item))
    check(path)
    if path.is_dir():
        for item in path.rglob('*'):
            check(item)
