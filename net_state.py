"""Deadline and cooperative cancellation for public metadata and artwork reads."""
from contextlib import contextmanager
from contextvars import ContextVar
import time
from urllib import request
from file_state import check_stop

_event=ContextVar('music_task_cancel',default=None)


@contextmanager
def task_scope(cancel):
    token=_event.set(cancel)
    try:yield
    finally:_event.reset(token)


def poll():
    check_stop(_event.get())


def read_response(response, deadline, limit):
    chunks=bytearray()
    read=getattr(response,'read1',response.read)
    while True:
        poll()
        if time.monotonic()>=deadline:
            raise TimeoutError('网络服务响应超时。')
        chunk=read(min(65536,limit+1-len(chunks)))
        if not chunk:
            poll()
            return bytes(chunks)
        chunks.extend(chunk)
        if len(chunks)>limit:
            raise ValueError('网络服务响应过大。')


def read_url(url,timeout=20,limit=32*1024*1024):
    poll()
    deadline=time.monotonic()+timeout
    gap=min(timeout,5) if _event.get() is not None else timeout
    with request.urlopen(url,timeout=gap) as response:
        return read_response(response,deadline,limit)
