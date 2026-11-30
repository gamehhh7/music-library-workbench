"""Independent pre-release checks on self-generated files. Invoke only in a new isolated directory."""
from pathlib import Path
from contextlib import contextmanager
from unittest.mock import patch
from types import SimpleNamespace
import json
import os
import shutil
import sys
import threading
import time
import traceback
import argparse
args = argparse.ArgumentParser(description="复测 v1.1 的回退、并发、预览和入口边界")
args.add_argument("--work", type=Path, required=True)
root = args.parse_args().work.resolve()
src = Path(__file__).resolve().parents[1]
if root.is_relative_to(src) or src.is_relative_to(root):
    raise ValueError("请指定项目外的全新测试目录")
root.mkdir(parents=True, exist_ok=False)
(root/'temp').mkdir()
os.environ.update(MOVPKG_STATE_DIR=str(root/'profile'),TEMP=str(root/'temp'),TMP=str(root/'temp'))
sys.path[:0]=[str(src),str(src/'dev')]
from review_fixtures import toy,plain_package,quiet,KEEP,DONOR,NAMES,native_bytes,pid,tone
from file_state import atomic_json,package_digest,digest,read_guard,read_json
import library_migration as W
import library_bridge as B
import library_merge_ui as UI
import music_library as M
import catalog_id as CID
import decrypt_movpkg as E
import export_store as store
import gui
from tkinter import Tk
from tkinter import ttk

def observed_error(fn):
    try:fn()
    except (ValueError,OSError,RuntimeError) as e:return type(e).__name__+': '+str(e)
    return ''

def arrange_staged(t):
    r=read_json(t.session/'session.json')['plan']['tracks'][0]
    stage=t.pkg.with_name('.retire-'+'1'*32+'-'+t.pkg.name)
    t.pkg.rename(stage)
    atomic_json(t.session/('retire-'+r['original_id']+'.json'),dict(phase='staged',source=str(t.pkg),stage=str(stage),sha256=r['source_sha256']))
    return stage,r

def rollback_denied(d):
    t=toy(d/'fixture')
    stage,r=arrange_staged(t)
    live=digest(t.lib)
    with read_guard(t.lib):
        outcome=observed_error(lambda:W.rollback(t.session))
    protected=(digest(t.lib)==live)
    data=dict(error=outcome,live_still_candidate=protected,original_name_exists=t.pkg.exists(),staged_name_exists=stage.exists(),
              rollback_receipt=(t.session/'rollback.json').exists(),journal=(t.session/'rollback-journal.json').exists(),
              wizard_actions=sorted(UI.session_view(str(t.session))[0]))
    assert outcome and protected and not data['rollback_receipt'],data
    retry=W.rollback(t.session)
    data['after_release_retry_ok']=bool(retry['ok'] and package_digest(t.pkg)==r['source_sha256'])
    assert not data['original_name_exists'] and data['staged_name_exists'] and data['after_release_retry_ok'],data
    return data

def rollback_change(d):
    t=toy(d/'fixture')
    original=read_json(t.session/'session.json')['plan']['tracks'][0]['source_sha256']
    changed=threading.Event();start=threading.Event()
    result={}
    def sync_write():
        if not start.wait(20):return
        try:
            (t.pkg/'piece.frag').write_bytes(b'isolated concurrent source update')
            result['writer']='updated'
        except OSError as e:result['writer']=str(e)
        finally:changed.set()
    thread=threading.Thread(target=sync_write)
    thread.start()
    @contextmanager
    def coordinate(path,**kw):
        with read_guard(path,**kw):
            if Path(path)==t.lib:
                start.set()
                assert changed.wait(4)
            yield
    try:
        with patch.object(W,'read_guard',side_effect=coordinate):
            res=W.rollback(t.session)
        result['rollback_ok']=bool(res and res['ok'])
    except (ValueError,OSError) as e:result['error']=str(e)
    finally:thread.join(6)
    result.update(expected_source=original,actual_source=package_digest(t.pkg),live_tracks=[dict(id=r.data['id'],path=r.data.get('filepath')) for r in M.records(t.lib)['tracks']],
                  snapshot_restored=digest(t.lib)==digest(t.session/'before.musicdb'),receipt=(t.session/'rollback.json').exists())
    assert changed.is_set() and result.get('error') and not result['snapshot_restored'] and not result['receipt'],result
    return result

def two_appliers(d):
    # Hold the session mutex before a concurrent apply can acquire it, then rebuild normally.
    from contextlib import contextmanager
    t=toy(d/'fixture',for_apply=True)
    entered=threading.Event();result={}
    first_checks=read_json(t.session/'candidate-checks.json')
    actual_lock=W.operation_lock
    def launch():
        try:
            W.apply(t.session)
            result['first_apply']='ok'
        except (ValueError,OSError) as e:result['first_apply']=type(e).__name__+': '+str(e)
    @contextmanager
    def observe_lock(path,*args,**kw):
        if threading.current_thread() is worker and Path(path)==t.session:entered.set()
        with actual_lock(path,*args,**kw):yield
    worker=threading.Thread(target=launch)
    with patch.object(W,'operation_lock',side_effect=observe_lock):
        with actual_lock(t.session):
            worker.start()
            assert entered.wait(12)
            # ordinary play-count update, then an ordinary candidate rebuild
            t.lib.write_bytes(native_bytes([(KEEP,t.pkg,True,8),(DONOR,t.imported,False,0)],t.reg_lists))
            newer=W.build_candidate(t.session,log=quiet)
        worker.join(20)
    assert not worker.is_alive()
    result['updated_plan']=first_checks['source_sha256']!=newer['source_sha256']
    result['old_writes_on_conflict']=(t.session/'installed.json').exists()
    result['retry_on_current_plan']=bool(W.apply(t.session))
    result['play_count']=next(r.data['play_count'] for r in M.records(t.lib)['tracks'] if r.data['id']==pid(KEEP))
    assert result['first_apply']=='ok' and result['updated_plan'] and result['retry_on_current_plan'] and result['play_count']==8,result
    return result

def preview_change(d):
    pkg,_=plain_package(d/'material')
    def label(p,i,name):
        boot=p/'boot.xml'
        text=boot.read_text('utf8')
        if '<Info>' in text:text=text.split('<Info>')[0]+'</Root>'
        boot.write_text(text.replace('</Root>',f'<Info>_A{i}_audio</Info></Root>'),encoding='utf8')
        atomic_json(CID.LOOKUP_CACHE/f'jp-{i}-song.json',{'results':[dict(wrapperType='track',trackId=i,collectionId=100,trackName=name,
                  artistName='Fixture',collectionName='Audit album',trackNumber=1,discNumber=1)]})
    label(pkg,123456789,'song A')
    tk=Tk();tk.geometry('1280x790+10000+10000')
    app=gui.App(tk)
    app.var_target.set(str(pkg.parent));app.var_out.set(str(d/'out'))
    app.var_auto.set(False);app.var_country.set('jp');app.var_cover.set(False);app.var_lyrics.set(False)
    app.var_album.set('');app.var_organize.set('不分类（直接保存）')
    app.var_verify.set(True);app.var_jobs.set(1);app.var_prewarm.set(False)
    def wait(kind):
        limit=time.monotonic()+22
        while time.monotonic()<limit:
            tk.update()
            if not app.busy and app._steps.get(kind) not in ('进行中',None):break
            time.sleep(.015)
        assert app._steps.get(kind)=='完成',(kind,app._steps,app._logs[-5:])
    def walk(w):
        yield w
        for c in w.winfo_children():yield from walk(c)
    try:
        tk.update();app.btn_preview.invoke();wait('preview')
        from tkinter.scrolledtext import ScrolledText
        preview=next(w for w in walk(app._in_body) if isinstance(w,ScrolledText)).get('1.0','end').strip()
        shown=app.f_in.winfo_ismapped() and app.txt.winfo_ismapped()
        confirm=next(w for w in walk(app._in_body) if isinstance(w,ttk.Button) and w.cget('text')=='确认并开始导出')
        p2=pkg.with_name('02 After preview.movpkg')
        shutil.copytree(pkg,p2);label(p2,123456790,'song B')
        confirm.invoke();wait('decrypt')
        exports=store.rows(d/'out')
        assert shown and len(exports)==1 and Path(exports[0]['path'])==pkg and exports[0]['verified_after_tag'],exports
        return dict(preview=preview,visible_inline_and_log=bool(shown),committed=[{'source':r['path'],'output':r['out'],'verified':r.get('verified_after_tag')} for r in exports],extra_source=str(p2),initial_source=str(pkg))
    finally:
        saving=getattr(app,'_config_save_thread',None)
        if saving:saving.join(5)
        tk.destroy()

def portable(d):
    music=d/'profile'/'Music'
    db=music/'Apple Music'/'Apple Music Library.musiclibrary'/'Library.musicdb'
    src=music/'Apple Music'/'Media'
    out=music/'MovpkgMusic Exports'
    tk=Tk()
    tk.withdraw()
    try:
        with patch.object(UI,'DEFAULT_DB',str(db)), patch.object(UI,'default_export',return_value=out):
            panel=UI.MergePanel(tk,source=str(src))
        session=Path(panel.values['session'].get())
        def disjoint(a,b):
            return not (a.is_relative_to(b) or b.is_relative_to(a))
        assert session.drive==db.drive and all(disjoint(session,p) for p in (db.parent,src,out)) and disjoint(src,out)
        panel.values['source'].set(str(music))
        panel.values['output'].set(str(d/'elsewhere'))
        updated=Path(panel.values['session'].get())
        assert disjoint(updated,music) and updated.drive==db.drive
        panel.values['session'].set(str(d/'manual'))
        panel.values['database'].set(str(d/'elsewhere'/'Library.musicdb'))
        assert panel.values['session'].get()==str(d/'manual')
        assert UI.default_session(db,db.anchor,out)==''
        assert Path(UI.DEFAULT_SOURCE)==Path.home()/'Music'/'Apple Music'/'Media'
        return dict(default_session=str(session),after_source_change=str(updated),manual_path_preserved=True,
                    root_overlap_rejected=True)
    finally:tk.destroy()


def login_argument(d):
    # Observe the path passed to lookup without starting a process, opening any credentials or using an executable.
    seen=[]
    def record(directory):
        seen.append(str(directory))
        return None
    old=os.getcwd()
    try:
        os.chdir(d)
        opts=E.Options()
        opts.wrapper_dir=''
        with patch.object(E,'_opts_from_args',return_value=opts),patch.object(E,'find_wrapper_exe',side_effect=record):
            ret=E.cmd_login(SimpleNamespace(wrapper_dir='',probe_only=True))
    finally:os.chdir(old)
    # E.find_wrapper_exe('') is what the narrow historical test checks.
    assert seen==[''] and ret!=0 and E.find_wrapper_exe('') is None,(seen,ret)
    return dict(expected_empty_argument='',actual_argument=seen[0],returncode=ret,direct_empty_lookup=E.find_wrapper_exe('') is None,any_backend_started=False)

def plan_digest(d):
    t=toy(d/'initial',stop_after_begin=True)
    different=d/'other.m4a';tone(different,880)
    expected=digest(t.audio);replacement=digest(different)
    original_probe=B.E.audio_spec
    denied=[]
    def concurrent_write(path,*args,**kwargs):
        if Path(path)==t.audio:
            try:shutil.copyfile(different,t.audio)
            except PermissionError:denied.append(True)
        return original_probe(path,*args,**kwargs)
    with patch.object(B.E,'audio_spec',side_effect=concurrent_write):
        plan=B.make_plan(t.audio.parent,t.pkg.parent,log=quiet)
    prepared=B.prepare(plan,d/'bridge-prepared',log=quiet)
    assert denied and expected!=replacement and plan['tracks'][0]['audio_sha256']==expected
    assert prepared['results'][0]['verified'] and prepared['results'][0]['sha256']==expected
    shutil.copyfile(different,t.audio)
    refused=observed_error(lambda:B.make_plan(t.audio.parent,t.pkg.parent,log=quiet))
    assert refused
    return dict(writer_denied=True,exported=expected,prepared=prepared['results'][0]['sha256'],after_change=refused)


def rollback_new_member(d):
    t=toy(d/'fixture')
    candidate=digest(t.lib)
    real_swap=W.replace_with_backup
    calls=[]
    addition=t.pkg/'new-member.frag'
    def swap(stage,live,prev):
        real_swap(stage,live,prev)
        calls.append(str(prev))
        if len(calls)==1:
            addition.write_bytes(b'user added a new member')
    with patch.object(W,'replace_with_backup',side_effect=swap):
        refused=observed_error(lambda:W.rollback(t.session))
    assert refused and digest(t.lib)==candidate and not (t.session/'rollback.json').exists()
    assert addition.read_bytes()==b'user added a new member' and len(calls)==2,(refused,calls)
    return dict(rejected=refused,candidate_preserved=True,new_member_preserved=True,swaps=calls)


def rollback_receipt_failure(d):
    t=toy(d/'fixture')
    stage,row=arrange_staged(t)
    write=W.B.write_json_new
    def fail_receipt(path,*args,**kwargs):
        if Path(path).name=='rollback.json':
            raise OSError('simulated receipt storage failure')
        return write(path,*args,**kwargs)
    with patch.object(W.B,'write_json_new',side_effect=fail_receipt):
        failed=observed_error(lambda:W.rollback(t.session))
    assert failed and digest(t.lib)==digest(t.session/'before.musicdb') and not stage.exists()
    assert package_digest(t.pkg)==row['source_sha256'] and not (t.session/'rollback.json').exists()
    assert W.rollback(t.session)['ok'] and (t.session/'rollback.json').is_file()
    return dict(interrupted=failed,source_available=True,retry_committed=True)


cases=(rollback_denied,rollback_change,two_appliers,preview_change,portable,login_argument,plan_digest,rollback_new_member,rollback_receipt_failure)
data={}
for f in cases:
    d=root/f.__name__;d.mkdir()
    try:data[f.__name__]=f(d)
    except Exception:data[f.__name__]={'test_error':traceback.format_exc()}
    atomic_json(root/'observed.json',data)
    print(f.__name__,json.dumps(data[f.__name__],ensure_ascii=False),flush=True)
raise SystemExit(int(any('test_error' in item for item in data.values())))
