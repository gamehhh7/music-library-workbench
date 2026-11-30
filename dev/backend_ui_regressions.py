"""Desktop workflow and backend contracts. All writable files are created in a new private work directory."""
import argparse
from contextlib import contextmanager
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback
from unittest.mock import patch
from urllib.parse import urlsplit
from tkinter import Tk, Toplevel

PROJECT=Path(__file__).resolve().parents[1]
parser=argparse.ArgumentParser()
parser.add_argument('--work',type=Path,required=True)
parser.add_argument('--runtime',type=Path,help='可选的无账号测试服务程序目录，执行真实 QEMU --version')
args=parser.parse_args()
work=args.work.resolve()
if work.is_relative_to(PROJECT) or PROJECT.is_relative_to(work):
    raise SystemExit('请使用项目外尚不存在的测试目录。')
work.mkdir(parents=True,exist_ok=False)
temp=work/'temp'
temp.mkdir()
os.environ.update(MOVPKG_STATE_DIR=str(work/'state'),TEMP=str(temp),TMP=str(temp),PYTHONUTF8='1',PYTHONDONTWRITEBYTECODE='1')
sys.path.insert(0,str(PROJECT))
from review_fixtures import E, W, U, CID, MP4, SID, quiet, tone, plain_package, toy
from file_state import atomic_json,digest,read_json
import gui
import library_merge_ui as merge

def cli(*args):
    return subprocess.run([sys.executable,'-B',str(PROJECT/'desktop_entry.py'),'--cli',*map(str,args)],
                          cwd=work,stdin=subprocess.DEVNULL,capture_output=True,timeout=15,encoding='utf-8',errors='replace')

@contextmanager
def service():
    modes={'/status':(200,{'code':0,'data':{'regions':[]}},0)}
    calls=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            path=urlsplit(self.path).path
            calls.append(path)
            code,body,delay=modes.get(path,(404,{},0))
            if delay>0:time.sleep(delay)
            content=body if isinstance(body,bytes) else json.dumps(body).encode('utf-8')
            try:
                self.send_response(code)
                self.send_header('Content-Length',str(len(content)))
                self.end_headers()
                if path=='/status' and delay<0:
                    for i in range(0,len(content),4):
                        self.wfile.write(content[i:i+4]);self.wfile.flush();time.sleep(-delay)
                else:self.wfile.write(content)
            except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    worker=threading.Thread(target=server.serve_forever,daemon=True)
    worker.start()
    try:yield 'http://127.0.0.1:'+str(server.server_port),modes,calls
    finally:
        server.shutdown()
        server.server_close()
        worker.join()

def ready(regions):
    return {'code':0,'data':{'regions':regions}}

def backend_contract(root):
    with service() as (url,modes,calls):
        for code,body,expected in [(200,ready(['jp']),(True,True,0)),(200,ready([]),(True,False,2)),
                (200,{'code':8,'data':{'regions':['jp']}},(False,False,3)),
                (200,{'code':0,'data':{'regions':'jp'}},(False,False,3)),(200,b'{',(False,False,3)),
                (503,{},(False,False,3)),(200,b'a'*67000,(False,False,3))]:
            modes['/status']=(code,body,0)
            status=E.wrapper_status(url,.5)
            assert status['reachable'] and (status['ok'],status['ready'])==expected[:2],status
            result=cli('service-status','--wrapper',url)
            assert result.returncode==expected[2],(result.stdout,result.stderr)
            assert 'raw' not in json.loads(result.stdout)
        modes['/status']=(200,ready(['jp']),.6)
        start=time.monotonic()
        assert not E.wrapper_status(url,.12)['ok'] and time.monotonic()-start<.55
        modes['/status']=(200,ready(['jp']),-.05)
        start=time.monotonic()
        slow=E.wrapper_status(url,.16)
        assert slow['reachable'] and not slow['ok'] and time.monotonic()-start<.45,slow
        modes['/status']=(200,ready(['jp']),0)
        assert E.wrapper_status(url,.5)['ready']
        assert cli('service-status','--wrapper',url,'--timeout','nan').returncode==3
    assert not E.wrapper_status(url,.5)['reachable']
    return '真实回环 HTTP：7 种状态及 CLI 退出码、超时重试、停服拒绝连接'

def m4p_failure(root):
    track=root/'test.m4p'
    tone(track,620)
    meta=MP4(track)
    meta['cnID']=[SID]
    meta.save()
    initial=digest(track)
    CID.LOOKUP_CACHE.mkdir(parents=True,exist_ok=True)
    for country in ('jp','us'):
        atomic_json(CID.LOOKUP_CACHE/f'{country}-{SID}-song.json',{'results':[dict(wrapperType='track',trackId=SID,collectionId=999,
                    trackName='Fixture',artistName='Test',collectionName='Fixture',trackNumber=1,discNumber=1)]})
    with service() as (url,modes,calls):
        out=root/'out'
        cmd=('decrypt',track,'--out',out,'--no-auto-album','--no-cover','--organize','off','--wrapper',url)
        for regions,want in (([],False),(['jp'],True)):
            calls.clear()
            modes['/status']=(200,ready(regions),0)
            modes['/m3u8']=(200,{'code':74,'msg':'fixture refusal'},0)
            result=cli(*cmd)
            assert result.returncode!=0 and '/status' in calls and ('/m3u8' in calls)==want,(result.stdout,result.stderr,calls)
            assert not list(out.rglob('*.m4a')) and digest(track)==initial
            manifest=out/'_decrypt-report.json'
            assert not manifest.exists() or not any(r.get('ok') for r in read_json(manifest))
    return '带 cnID 的合成 M4P 走真实 CLI；空地区提前停止，业务拒绝保留源并拒绝发布成品'

def lyrics_contract(root):
    audio=root/'tone.m4a'
    tone(audio,410)
    with service() as (url,modes,calls):
        modes['/lyrics']=(200,{'code':0,'data':{'lyrics':'<tt><body><p begin="1.20s">Fixture line</p></body></tt>'}},0)
        text=U.add_lyrics(audio,url,SID)
        assert 'Fixture line' in text and 'Fixture line' in MP4(audio)['©lyr'][0] and E.verify_audio(audio)[0]
        before=digest(audio)
        modes['/lyrics']=(503,{},0)
        try:U.add_lyrics(audio,url,SID)
        except OSError:pass
        else:raise AssertionError('服务故障被当作成功')
        assert digest(audio)==before
    return 'HTTP 歌词、真实 MP4 标签写入和解码；503 后音频字节保持一致'

def startup_probe(root):
    empty=root/'empty'
    empty.mkdir()
    (empty/'wrapper-lite-qemu.exe').touch()
    result=cli('login','--probe-only','--wrapper-dir',empty)
    assert result.returncode==2 and '缺少' in result.stdout,(result.returncode,result.stdout,result.stderr)
    if args.runtime:
        disk=args.runtime/'qemu/data.img'
        before=(disk.stat().st_size,disk.stat().st_mtime_ns) if disk.exists() else None
        result=cli('login','--probe-only','--wrapper-dir',args.runtime)
        assert result.returncode==0 and 'QEMU' in result.stdout,(result.stdout,result.stderr)
        if before:assert before==(disk.stat().st_size,disk.stat().st_mtime_ns)
        return '缺依赖非零退出；真实 QEMU --version 成功，测试账号盘时间与大小一致'
    return '缺依赖非零退出；本次未指定真实 QEMU 路径'

def pump(window,condition,limit=8):
    end=time.monotonic()+limit
    while time.monotonic()<end:
        window.update()
        if condition():return
        time.sleep(.012)
    raise AssertionError('等待 Tk 操作超时')

def enabled(widget):
    return 'disabled' not in widget.state()

def selection(root):
    tk=Tk()
    tk.withdraw()
    app=gui.App(tk)
    try:
        p,_=plain_package(root/'first')
        other=p.parent/'02 B.movpkg'
        from shutil import copytree
        copytree(p,other)
        app.var_target.set(str(p.parent));app.var_out.set('')
        assert enabled(app.btn_scan) and not enabled(app.btn_go)
        app.btn_scan.invoke()
        pump(tk,lambda:not app.busy)
        assert app._checked=={str(p),str(other)} and enabled(app.btn_test)
        app._apply_row(dict(name=str(p),status='✔ 完成'))
        app._apply_row(dict(name=str(other),status='✘ 失败'))
        app.var_filter.set('失败')
        app._filter_rows()
        app._select_all(False)
        assert app._checked=={str(p)}
        app._select_all(True)
        assert app._checked=={str(p),str(other)}
        app.var_filter.set('已解密')
        app._filter_rows()
        app._select_all(False)
        assert app._checked=={str(other)}
        third=p.parent/'03 C.movpkg'
        copytree(p,third)
        app.btn_scan.invoke()
        pump(tk,lambda:not app.busy)
        assert app._checked=={str(other)} and '1 / 3' in app.var_selection.get()
        seen=[]
        def sample(pkgs,*args,**kwargs):
            seen.extend(pkgs)
            return [dict(ok=True)]
        with patch.object(E,'check_sample',side_effect=sample):
            app.btn_test.invoke()
            pump(tk,lambda:not app.busy)
        assert seen==[other],seen
        app.var_filter.set('全部');app._filter_rows();app._select_all(False)
        app.var_out.set(str(root/'out'))
        assert not enabled(app.btn_go) and not enabled(app.btn_test) and enabled(app.btn_verifyall)
        app.var_target.set(str(root/'changed'))
        assert not app.rows and not app._checked and app._scan_root is None
        app.var_target.set('')
        assert not enabled(app.btn_go) and enabled(app.btn_verifyall) and enabled(app.btn_selftest)
    finally:tk.destroy()
    return '真实 Tk：无输出可扫描、可见行勾选、同目录新增曲目、样本按勾选取样、换源清除旧状态'

def busy_and_service(root):
    tk=Tk();tk.withdraw()
    app=gui.App(tk)
    try:
        app.var_target.set(str(root))
        gate=threading.Event();ticks=[]
        app.run_bg(lambda logger:gate.wait(2),'gate')
        tk.after(20,lambda:ticks.append(True))
        pump(tk,lambda:bool(ticks))
        assert app.busy and not enabled(app.btn_merge) and all(not enabled(w) for w in app._path_controls)
        assert enabled(app.btn_cancel) and not enabled(app.btn_scan)
        gate.set()
        pump(tk,lambda:not app.busy)
        assert all(enabled(w) for w in app._path_controls) and enabled(app.btn_merge) and not enabled(app.btn_stop_service)
        with service() as (url,modes,calls):
            app.var_wrapper.set(url)
            for body,needle in (({'code':7},'响应异常'),(ready([]),'尚无'),(ready(['jp']),'服务就绪')):
                modes['/status']=(200,body,0)
                app.btn_status.invoke()
                pump(tk,lambda: not app._checking_wrapper)
                assert needle in str(app.lbl_status['text']),(needle,app.lbl_status['text'])
        app._settings={'keep_alive':True,'kill_on_exit':True}
        app._restore_settings()
        assert not app.var_kill_on_exit.get()
        app.var_kill_on_exit.set(True)
        app._persist_settings()
        cfg=read_json(app._settings_path)
        assert cfg['stop_owned_service_on_exit'] and 'keep_alive' not in cfg
        if getattr(app,'_config_save_thread',None):app._config_save_thread.join(3)
    finally:tk.destroy()
    return '真实 Tk：忙时路径锁定、心跳和停止按钮、三种后端状态、服务所有权、旧退出设置迁移'

def merge_flow(root):
    t=toy(root/'prepared',stop_after_begin=True)
    tk=Tk();tk.withdraw();panel=merge.MergePanel(tk)
    try:
        def refresh(folder,action):
            panel.values['session'].set(str(folder));panel.refresh()
            pump(tk,lambda:action in panel.allowed)
        refresh(t.session,'prepare')
        assert panel.values['database'].get()==str(t.lib) and not enabled(panel.path_fields['database'][0])
        assert not enabled(panel.open_button) and not enabled(panel.buttons['apply'])
        panel.buttons['prepare'].invoke()
        pump(tk,lambda:'open-import' in panel.allowed,15)
        assert enabled(panel.open_button) and enabled(panel.buttons['candidate']) and not enabled(panel.buttons['recycle-sources'])
        with patch.object(W,'build_candidate',side_effect=ValueError('fixture registration missing')):
            panel.buttons['candidate'].invoke()
            pump(tk,lambda:not panel.busy and 'candidate' in panel.allowed)
        assert 'fixture registration missing' in panel.status.get()
        corrupt=root/'corrupt';corrupt.mkdir();(corrupt/'session.json').write_bytes(b'{')
        panel.values['session'].set(str(corrupt));panel.refresh()
        pump(tk,lambda:'无法读取' in panel.status.get())
        assert not panel.allowed and not enabled(panel.open_button)
        complete=root/'complete';complete.mkdir()
        state=read_json(t.session/'session.json')
        state['plan']['tracks']=[];state['already_linked']=[{'original_id':'fixture'}]
        atomic_json(complete/'session.json',state)
        panel.values['session'].set(str(complete));panel.refresh()
        pump(tk,lambda:'无需导入' in panel.status.get())
        assert not panel.allowed and not enabled(panel.buttons['prepare'])
        refresh(root/'brand-new','begin')
        assert enabled(panel.path_fields['source'][0]) and not enabled(panel.open_button)
    finally:tk.destroy()
    return '合并面板以真实会话进度开放下一步，锁定已绑定路径，保留失败原因，损坏或全已关联时阻止操作'

def begin_retry(root):
    t=toy(root/'fixture',stop_after_begin=True)
    stored=read_json(t.session/'session.json')['plan']
    plan=W.make_plan(t.lib,stored['output_root'],stored['source_root'],log=quiet)
    fresh=root/'next'
    before=digest(t.lib)
    with patch.object(W.shutil,'copyfileobj',side_effect=OSError(errno.ENOSPC,'injected no space')):
        try:W.begin(t.lib,plan,fresh,log=quiet)
        except OSError as exc:assert exc.errno==errno.ENOSPC
        else:raise AssertionError('空间故障未拦截')
    assert not fresh.exists() and digest(t.lib)==before
    W.begin(t.lib,plan,fresh,log=quiet)
    assert read_json(fresh/'session.json')['before_sha256']==before and digest(fresh/'before.musicdb')==before
    return '创建会话时注入 ENOSPC，正式任务名可直接重试，实际库与成功快照摘要一致'

def verify_then_retire(root):
    t=toy(root/'fixture',for_apply=True)
    with patch.object(W,'_verify_locked',side_effect=OSError('injected interruption before verification')):
        try:W.apply(t.session)
        except OSError:pass
    atomic_json(t.session/'verification-stale.json',dict(ok=True,tracks=[],candidate_sha256='stale'))
    before=merge.session_view(str(t.session))[0]
    assert before=={'verify','rollback'} and t.pkg.exists()
    W.verify(t.session,log=quiet)
    assert 'recycle-sources' in merge.session_view(str(t.session))[0]
    W.recycle_sources(t.session,log=quiet)
    actions,_,text=merge.session_view(str(t.session))
    assert 'recycle-sources' not in actions and '1/1' in text and not t.pkg.exists()
    return '应用后先验证，逐项实际进入 Windows 回收站，界面用回执显示 1/1 并关闭重复回收'

def audit_fixes(root):
    # R01: decrypt_movpkg imports os at module level; empty wrapper_dir returns None
    assert hasattr(E, 'os') and E.find_wrapper_exe('') is None and E.find_wrapper_exe('   ') is None
    # R03: atomic_json preserves original FileExistsError even when cleanup recycle fails
    existing = root / 'exist.json'
    existing.write_text('{}', encoding='utf-8')
    import file_state as FS
    with patch.object(FS, 'recycle_path', side_effect=PermissionError('recycle unavailable')):
        try:
            FS.atomic_json(existing, {'a': 1}, exclusive=True)
        except FileExistsError:
            pass
        else:
            raise AssertionError('original FileExistsError masked by cleanup failure')
    # R05: library_db_candidate rejects a user playlist named "已下载"
    import library_db_candidate as C
    from review_fixtures import native_bytes, KEEP, DONOR, pid
    db = root / 'user_dl.musicdb'
    audio = root / 'a.m4a'
    tone(audio, 440)
    # 4th playlist has non-system header flags even if named '已下载'
    db.write_bytes(native_bytes([(KEEP, audio, True, 1), (DONOR, audio, False, 0)],
                                [('####!####', [KEEP, DONOR]), ('音乐', [KEEP, DONOR]),
                                 ('已下载', [KEEP, DONOR]), ('已下载', [KEEP, DONOR])]))
    try:
        C.remove_test_import(db, root / 'cand.musicdb', pid(KEEP), pid(DONOR))
    except ValueError as exc:
        assert '用户歌单' in str(exc)
    else:
        raise AssertionError('user playlist named 已下载 was modified')
    db = root / 'PortableMusic' / 'Apple Music Library.musiclibrary' / 'Library.musicdb'
    sess = merge.default_session(db)
    assert 'MovpkgMusic Sessions' in str(sess) and sess.drive.casefold() == db.drive.casefold()
    # R07 & R08: inline login keeps log widget visible; target change resets filter; dark/light theme switch works; empty report blocked
    tk = Tk()
    tk.withdraw()
    app = gui.App(tk)
    try:
        app.var_wdir.set(str(root))
        (root / 'wrapper-lite-qemu.exe').touch()
        app.do_login()
        tk.update()
        assert app.f_in.winfo_manager() == 'pack' and app.txt.winfo_manager() == 'pack' and app.f_list.winfo_manager() == ''
        app._inline_end()
        tk.update()
        assert app.f_in.winfo_manager() == '' and app.f_list.winfo_manager() == 'pack' and app.txt.winfo_manager() == 'pack'
        app.var_theme.set('暗色'); app._apply_theme(); tk.update()
        app.var_theme.set('浅色'); app._apply_theme(); tk.update()
        # A guest can exit well after the initial six-second startup check.
        class LateExit:
            def wait(self, timeout=None):
                if timeout is not None:
                    raise subprocess.TimeoutExpired('fixture',timeout)
                return 7
            def poll(self):return 7
        from queue import Queue
        child=LateExit()
        callbacks=Queue()
        with patch.object(app,'wrapper_proc',child),patch.object(app,'q',callbacks):
            app._wrapper_online=True
            app._watch_exit(Path('fixture.exe'),[],1)
            tag,notify=callbacks.get_nowait()
            assert tag=='call'
            notify()
            assert not app._wrapper_online and '返回码 7' in str(app.lbl_status['text'])
        app._records = []
        try:
            app.export_report()
        except ValueError:
            pass
        else:
            raise AssertionError('empty export_report should refuse before dialog')
        # R02: build_candidate refuses when installed.json exists even without install-journal.json
        t = toy(root / 'cand_guard', for_apply=False)
        (t.session / 'install-journal.json').rename(t.session / 'old-journal.json')
        try:
            W.build_candidate(t.session, log=quiet)
        except ValueError as exc:
            assert '已切换' in str(exc)
        else:
            raise AssertionError('build_candidate allowed after installed.json')
    finally:
        tk.destroy()
    return '复审修复回归：os导入、异常保留、歌单结构识别、便携路径、内联保留日志、主题切换与状态守卫均通过'


tests=(backend_contract,m4p_failure,lyrics_contract,startup_probe,selection,busy_and_service,merge_flow,begin_retry,verify_then_retire,audit_fixes)
results=[]
for test in tests:
    folder=work/test.__name__;folder.mkdir()
    try:
        detail=test(folder)
        results.append(dict(test=test.__name__,ok=True,detail=detail))
    except Exception:
        results.append(dict(test=test.__name__,ok=False,error=traceback.format_exc()))
    atomic_json(work/'results.json',results)
    print(('PASS' if results[-1]['ok'] else 'FAIL'),test.__name__,results[-1].get('error',''),flush=True)
print(f'{sum(row["ok"] for row in results)}/{len(results)}',flush=True)
raise SystemExit(0 if all(row['ok'] for row in results) else 1)
