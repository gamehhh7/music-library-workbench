"""Isolation-first verification using generated clear audio and generated native-shaped records."""
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
import argparse
import errno
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid

BASE = Path(__file__).resolve().parents[1]
parser=argparse.ArgumentParser()
parser.add_argument('--work',type=Path,required=True,help='new, empty task directory for retained evidence')
args=parser.parse_args()
work=args.work.resolve()
if work.exists() or work==Path(work.anchor) or work.is_relative_to(BASE) or BASE.is_relative_to(work):
    raise SystemExit('测试目录须为项目外的新目录。')
work.mkdir(parents=True)
os.environ.update(MOVPKG_STATE_DIR=str(work/'state'),PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1',TEMP=str(work/'temp'),TMP=str(work/'temp'))
(work/'temp').mkdir()
sys.path.insert(0,str(BASE))
from review_fixtures import (E,B,W,M,U,CID,RP,MP4,KEEP,DONOR,OTHER,SID,NAMES,pid,
                             native_bytes,tone,toy,plain_package,quiet)
import export_store as store
from file_state import atomic_json,digest,package_digest,read_guard,read_json
import gui,gui_tasks,library_merge_ui
from tkinter import Tk
opts=replace(E.Options(),organize='off',cover=False,verify=True,auto_album=False,jobs=1)
results=[]
def expect_fail(fn):
    try:fn()
    except (OSError,ValueError,RuntimeError,E.TaskCancelled) as err:return type(err).__name__
    raise AssertionError('expected operation to fail safely')

def run(name,fn):
    directory=work/name
    directory.mkdir()
    try:
        detail=fn(directory)
        results.append(dict(name=name,ok=True,detail=detail))
    except Exception:
        results.append(dict(name=name,ok=False,error=traceback.format_exc()))
    atomic_json(work/'results.json',results)
    print(('PASS' if results[-1]['ok'] else 'FAIL')+' '+name, flush=True)
    if not results[-1]['ok']:print(results[-1]['error'],flush=True)

def cli(*arguments,rc=0):
    proc=subprocess.run([sys.executable,'-B',str(BASE/'desktop_entry.py'),'--cli',*map(str,arguments)],
                        cwd=work,capture_output=True,timeout=45,encoding='utf-8',errors='replace')
    assert proc.returncode==rc,(proc.returncode,proc.stdout[-1000:],proc.stderr[-900:])
    return proc.stdout

def catalog_track(tid=SID,name='Song'):
    return dict(wrapperType='track',trackId=tid,collectionId=71,trackName=name,artistName='Fixture artist',
                collectionName='Fixture album',trackNumber=1,discNumber=1,trackCount=1)

def new_media(root,high_resolution=False):
    root.mkdir(parents=True,exist_ok=True)
    pkg,n=plain_package(root,high_resolution=high_resolution)
    p=pkg/'boot.xml'
    p.write_text(p.read_text().replace('</Root>',f'<Info>_A{SID}_audio</Info></Root>'),encoding='utf-8')
    atomic_json(CID.LOOKUP_CACHE/f'jp-{SID}-song.json',{'results':[catalog_track()]})
    return pkg

def export(root,high_resolution=False):
    p=new_media(root,high_resolution=high_resolution)
    out=root/'output'
    args=('decrypt',p,'-o',out,'--organize','off','--no-cover','--no-auto-album','--jobs','1','--quality','auto' if high_resolution else '16/48000')
    cli(*args)
    row,=store.rows(out)
    assert row['source_sha256']==package_digest(p) and row['audio_sha256']==digest(row['out'])
    assert row['verified_after_tag'] and row['catalog']['track_id']==SID and abs(row['actual_duration']-6)<.1
    return p,out,row,args

def e2e(root):
    p,out,row,arguments=export(root)
    before=package_digest(p)
    cli(*arguments,'--skip-existing')
    assert any(item.get('skipped') for file in (out/'reports').glob('*.json') for item in read_json(file))
    cli(*arguments,'--frags','1')
    s,=(out/'_samples').glob('*.m4a')
    assert 0<float(E.audio_spec(s)['duration'])<2 and read_json(out/store.MANIFEST)==[row]
    assert digest(row['out'])==row['audio_sha256'] and package_digest(p)==before
    cli('testkey',p,'--no-auto-album','--limit',1)
    return {'full_seconds':row['actual_duration'],'sample_seconds':E.audio_spec(s)['duration'],'source_sha256':before}

def paths(root):
    p,out,row,arguments=export(root)
    before=package_digest(p)
    cli(*arguments,'--report',p/'boot.xml',rc=2)
    cli('decrypt',p,'-o',p/'inside','--no-auto-album',rc=2)
    cli(*arguments,'--report',out/'_library-links.json',rc=2)
    assert package_digest(p)==before and store.rows(out)==[row]
    old=out/'custom.json';old.write_text('{"other":true}')
    cli(*arguments,'--report',old,rc=2)
    assert read_json(old)=={'other':True}
    return '源、既有 JSON 及正式清单保留'

def ownership(root):
    a,out,row,arguments=export(root)
    b=new_media(root/'other')
    fake=E.decrypt_one_track(b,out,opts,{},log=quiet)
    assert not fake['ok'] and digest(row['out'])==row['audio_sha256']
    dest=root/'junk';dest.mkdir();(dest/Path(row['out']).name).write_bytes(b'x'*2050)
    bad=E.decrypt_one_track(a,dest,replace(opts,skip_existing=True),{},log=quiet)
    assert not bad['ok'] and not (dest/store.MANIFEST).exists()
    stream=a/'A'/'StreamInfoBoot.xml';stream.write_text(stream.read_text().replace('YES','NO'))
    blocked=E.decrypt_one_track(a,root/'incomplete',opts,{},log=quiet)
    assert not blocked['ok'] and not list((root/'incomplete').glob('*.m4a'))
    return [fake['reason'],blocked['reason']]

def album_cases(root):
    assert E._name_similar('雪','雪') and not E._name_similar('雪','雪だるま')
    p=new_media(root)
    t,c=CID.as_album_from_track(CID.resolve_package(p))
    mismatched={k:dict(v,trackId=SID+1) for k,v in t.items()}
    expect_fail(lambda:U.validate_album([p],mismatched))
    assert not E.decrypt_one_track(p,root/'wrong',opts,dict(tracks=mismatched,common=c),log=quiet)['ok']
    b=p.with_name('02 B.movpkg');b.mkdir()
    got={p:dict(track_id=SID,collection_id='1',disc=1,track=1,title='A',album='albumA'),
         b:dict(track_id=SID+1,collection_id='2',disc=1,track=1,title='B',album='albumB')}
    with patch.object(CID,'resolve_package',side_effect=lambda x,*a:got[x]):
        mixed=E.resolve_album(replace(opts,auto_album=True),p.parent,log=quiet)
        assert U.album_for(b,mixed)['common']['album']=='albumB'
        assert U.album_for(p,mixed)['tracks'][(1,1)]['title']=='A'
    with patch.object(CID,'resolve_package',return_value=None),patch.object(E,'collect_packages',return_value=[p]),patch.object(E,'track_titles_from_pkgs',return_value=['Song']):
        folder=root/'Known Artist'/'Album';folder.mkdir(parents=True)
        def suggest(q,*args):
            n='2' if q=='Song' else '1'
            return [dict(album_id=n,name='Album' if n=='2' else 'wrong',artist='Known Artist',score=100,track_count=1)]
        with patch.object(E,'search_album_candidates',side_effect=suggest),patch.object(E,'fetch_album_meta',side_effect=lambda n,*a:({(1,1):{'title':'Song' if n=='2' else 'different'}},{'album':'Album'})):
            assert E.resolve_album(replace(opts,auto_album=True),folder,log=quiet)['album_id']=='2'
    return '混放分流、同轨冲突与第二轮搜索通过'

def retag(root):
    p,out,row,arguments=export(root)
    tracks,common=CID.as_album_from_track(CID.resolve_package(p));album=dict(tracks=tracks,common=common)
    def broken(tmp,*a):Path(tmp).write_bytes(b'partial');raise OSError(errno.ENOSPC,'simulated full')
    with patch.object(U,'add_lyrics',side_effect=broken),patch.object(CID,'resolve_package',return_value={'error':'timeout'}):
        r=U.retag_one(p,out,replace(opts,lyrics=True),album)
    assert r['ok'] and r['lyrics_error'] and E.verify_audio(r['out'])[0]
    U.save_task_report(out,[dict(ok=False)],'failed')
    assert B.make_plan(out,p.parent,log=quiet)['tracks'][0]['audio_sha256']==r['audio_sha256']
    with patch.object(E,'fetch_bytes',side_effect=TimeoutError('fixture')):
        v=U.load_album_cover({'common':{'artwork':'https://example.invalid/100x100bb.jpg'}},p.parent,replace(opts,cover=True),log=quiet)
        assert not v.get('cover')
    impostor=root/'other.m4a';tone(impostor,880,6);RP.replace_output(impostor,Path(r['out']))
    expect_fail(lambda:B.make_plan(out,p.parent,log=quiet))
    assert not U.retag_one(p,out,opts,album)['ok']
    return '歌词副本损坏、超时、同长替换及子集历史均已覆盖'

def export_recovery(root):
    p=new_media(root);out=root/'out'
    with patch.object(store,'record',side_effect=OSError(errno.ENOSPC,'manifest full')):
        r=E.decrypt_one_track(p,out,opts,{},log=quiet)
    assert not r['ok'] and (out/store.INTENT).exists()
    plan=B.make_plan(out,p.parent,log=quiet)
    assert plan['tracks'][0]['audio_sha256']==digest(plan['tracks'][0]['audio'])
    assert not(out/store.INTENT).exists()
    return '落盘后重建清单并核对摘要'

def merge_cli(root):
    p,out,row,args=export(root,high_resolution=True)
    db=root/'lib'/'Library.musicdb';db.parent.mkdir()
    lists=[(n,[KEEP]) for n in NAMES]
    db.write_bytes(native_bytes([(KEEP,p,True,7)],lists));before=digest(db)
    session=root/'session';cli('merge','scan',db,out,p.parent,session)
    cli('merge','prepare',session,root/'local')
    prepared=read_json(session/'prepared.json');donor=Path(prepared['results'][0]['path'])
    item=prepared['results'][0]
    assert item['converted'] and item['spec']['sample_rate']==48000 and item['spec']['bits_per_raw_sample']==16
    assert item['sha256']!=row['audio_sha256']
    reg=[(n,[KEEP,DONOR] if i<3 else [KEEP]) for i,n in enumerate(NAMES)]
    db.write_bytes(native_bytes([(KEEP,p,True,7),(DONOR,donor,False,0)],reg))
    cli('merge','candidate',session);cli('merge','apply',session);cli('merge','verify',session)
    current=M.records(db)
    assert len(current['tracks'])==1 and current['tracks'][0].data['play_count']==7 and current['tracks'][0].data['favorite']
    assert all(v.data['tracks']==[pid(KEEP)] for v in current['playlists'])
    new_session=root/'reread';cli('merge','scan',db,out,p.parent,new_session)
    assert len(read_json(new_session/'session.json')['already_linked'])==1
    cli('merge','rollback',session)
    assert digest(db)==before and p.exists() and donor.exists()
    return 'CLI 导出→核对→准备→模拟原生登记→合并→验证→重复核对→逐字节回退'

def recover_switch(root):
    t=toy(root/'data',for_apply=True);old=digest(t.lib)
    copy=shutil.copyfileobj
    def full(src,dst):dst.write(src.read(9));raise OSError(errno.ENOSPC,'injected')
    with patch.object(W.shutil,'copyfileobj',side_effect=full):
        expect_fail(lambda:W.apply(t.session))
    assert digest(t.lib)==old and not(t.session/'installed.json').exists()
    original=W.B.write_json_new
    def miss_receipt(path,data):
        if Path(path).name=='installed.json':raise OSError('power loss after switch')
        return original(path,data)
    with patch.object(W.B,'write_json_new',side_effect=miss_receipt):
        expect_fail(lambda:W.apply(t.session))
    assert digest(t.lib)==t.checks['candidate_sha256'] and not(t.session/'installed.json').exists()
    W.apply(t.session)
    with patch.object(W.B,'write_json_new',side_effect=lambda p,d:(_ for _ in ()).throw(OSError('rollback power loss')) if Path(p).name=='rollback.json' else original(p,d)):
        expect_fail(lambda:W.rollback(t.session))
    assert digest(t.lib)==digest(t.session/'before.musicdb')
    W.rollback(t.session)
    return '磁盘写满、两种切换各自丢失最后回执后均恢复'

def locks_rollback(root):
    t=toy(root/'data',for_apply=True)
    with read_guard(t.lib):
        expect_fail(lambda:W.apply(t.session))
    assert digest(t.lib)==t.checks['source_sha256']
    W.apply(t.session)
    original=(t.pkg/'piece.frag').read_bytes()
    (t.pkg/'piece.frag').write_bytes(b'changed')
    expect_fail(lambda:W.rollback(t.session))
    (t.pkg/'piece.frag').write_bytes(original)
    live=t.lib.read_bytes()
    original_copy=shutil.copyfileobj
    def race(src,dst):
        original_copy(src,dst)
        t.lib.write_bytes(live+b'native change')
    with patch.object(W.shutil,'copyfileobj',side_effect=race):
        expect_fail(lambda:W.rollback(t.session))
    assert t.lib.read_bytes()==live+b'native change'
    t.lib.write_bytes(live)
    W.rollback(t.session)
    return '占用后可重试；回退时源漂移或库出现新写入均保留现场'

def rebuild(root):
    t=toy(root/'data',for_apply=True)
    t.lib.write_bytes(native_bytes([(KEEP,t.pkg,True,8),(DONOR,t.imported,False,0)],t.reg_lists))
    expect_fail(lambda:W.apply(t.session))
    checks=W.build_candidate(t.session,log=quiet)
    W.apply(t.session)
    assert checks['candidate_sha256']==digest(t.lib) and M.records(t.lib)['tracks'][0].data['play_count']==8
    return '失效候选可在同一会话重建'

def playlist_refs(root):
    expect_fail(lambda:toy(root/'user-duplicate',duplicate_list=True))
    t=toy(root/'data',for_apply=False)
    baseline=t.lib.read_bytes()
    edits=[
       ([(KEEP,t.imported,False,7)],[(n,[KEEP]) for n in NAMES]),
       ([(KEEP,t.imported,True,1)],[(n,[KEEP]) for n in NAMES]),
       ([(KEEP,t.imported,True,7)],[(n,[KEEP] if j!=3 else []) for j,n in enumerate(NAMES)]),
       ([(KEEP,t.imported,True,7)],[(n,[KEEP] if j!=2 else []) for j,n in enumerate(NAMES)]),
       ([(KEEP,t.imported,True,7),(OTHER,t.pkg,False,0)],[(n,[KEEP]) for n in NAMES]),
       ([(KEEP,t.imported,True,7),(OTHER,t.pkg/'piece.frag',False,0)],[(n,[KEEP]) for n in NAMES]),
       ([(KEEP,t.imported,True,7),(OTHER,t.imported,False,0)],[(n,[KEEP]) for n in NAMES])]
    for records,lists in edits:
        t.lib.write_bytes(native_bytes(records,lists))
        expect_fail(lambda:W.recycle_sources(t.session,log=quiet))
        assert t.pkg.exists()
    t.lib.write_bytes(baseline)
    return '用户同名歌单、收藏、次数、歌单引用、系统索引、额外源引用和重复本地记录'

def retire(root):
    t=toy(root/'data',for_apply=False)
    piece=t.pkg/'piece.frag';original=piece.read_bytes();piece.write_bytes(b'changed')
    expect_fail(lambda:W.recycle_sources(t.session,log=quiet));assert t.pkg.is_dir()
    piece.write_bytes(original)
    old=W.atomic_json
    def receipt(path,data,*a,**k):
        if Path(path).name.startswith('retire-') and data.get('phase')=='recycled':raise OSError('lost last receipt')
        return old(path,data,*a,**k)
    with patch.object(W,'atomic_json',side_effect=receipt):
        expect_fail(lambda:W.recycle_sources(t.session,log=quiet))
    assert not t.pkg.exists()
    assert W.recycle_sources(t.session,log=quiet)[0]['skipped']
    t.pkg.mkdir();(t.pkg/'new').write_bytes(b'keep')
    expect_fail(lambda:W.recycle_sources(t.session,log=quiet))
    assert (t.pkg/'new').is_file()
    return '真实 Windows 回收、回执补记、重现路径保留'

def selected(root):
    from unittest.mock import Mock
    target=root/'scan';target.mkdir();a=target/'a.movpkg';a.mkdir();b=target/'b.movpkg';b.mkdir()
    ns=SimpleNamespace(_scan_root=target,packages=[a],_checked={str(a)})
    assert gui_tasks.TaskUI._selected_packages(ns,target)==[a]
    tk=Tk();tk.withdraw();app=gui.App(tk);out=root/'out';out.mkdir()
    tone(out/'.movpkg-work'/'temporary.m4a',440);tone(out/'_samples'/'sample.m4a',440)
    (out/'bad.m4a').write_bytes(b'invalid')
    app.var_out.set(str(out));app.do_verify_all()
    end=time.monotonic()+10
    while app.busy and time.monotonic()<end:tk.update();time.sleep(.01)
    assert not app.busy and app._steps['verify']=='失败' and len(app._records)==1
    app._apply_row({'name':str(a),'spec':'ALAC','status':'待处理'})
    app._apply_row({'name':str(a),'status':'✔ 完成'})
    assert app._row_data[str(a)]['spec']=='ALAC'
    with patch.object(E,'port_listeners',side_effect=AssertionError('unowned process lookup')):
        app._stop_wrapper_sync(quiet=True)
    controller=SimpleNamespace(busy=True,request_stop=Mock())
    app._library_merge_controller=controller;app._on_close()
    assert controller.request_stop.called and tk.winfo_exists()
    controller.busy=False
    for i in range(30):
        try:tk.update()
        except Exception:break
        time.sleep(.02)
    return '选择集稳定、临时文件排除、行更新保留字段、等待合并退出'

def cancellation(root):
    trigger=threading.Event()
    t=threading.Timer(.25,trigger.set);t.start();then=time.monotonic()
    with patch.object(E.subprocess,'Popen',wraps=subprocess.Popen) as pop:
        expect_fail(lambda:E.run_media([sys.executable,'-B','-c','import time;time.sleep(25)'],cancel=trigger))
        assert pop.call_count==1
    assert time.monotonic()-then<3
    # Check the actual child handle rather than just the parent return value.
    called=[];factory=subprocess.Popen
    def keep(*a,**k):
        h=factory(*a,**k);called.append(h);return h
    with patch.object(E.subprocess,'Popen',side_effect=keep):
        expect_fail(lambda:E.run_media([sys.executable,'-B','-c','import time;time.sleep(25)'],timeout=.25))
    assert called[0].poll() is not None
    return '取消与超时均终止实际媒体子进程'

def gui_export(root):
    p=new_media(root)
    tk=Tk();tk.withdraw();app=gui.App(tk)
    app.var_target.set(str(p.parent));app.var_out.set(str(root/'out'))
    app.var_auto.set(False);app.var_cover.set(False);app.var_verify.set(True)
    app.var_album.set('');app.var_organize.set('不分类（直接保存）')
    def pump(kind):
        end=time.monotonic()+15
        while app.busy and time.monotonic()<end:tk.update();time.sleep(.01)
        tk.update()
        assert not app.busy and app._steps.get(kind)=='完成',(kind,app._steps,app._logs[-6:])
    try:
        app.scan();pump('scan')
        assert app._checked=={str(p)} and str(app.lbl_pb['text'])=='扫描完成 · 1 首'
        app.do_preview();pump('preview')
        app._inline_end()
        app.do_decrypt();pump('decrypt')
        row,=store.rows(root/'out')
        assert row['catalog']['track_id']==SID and row['verified_after_tag'] and E.verify_audio(row['out'])[0]
        app.scan();pump('scan')
        assert '已导出' in app._row_data[str(p)]['status']
        with Path(row['out']).open('ab') as f:f.write(b'changed')
        app.scan();pump('scan')
        assert '已导出' not in app._row_data[str(p)]['status']
    finally:
        saving=getattr(app,'_config_save_thread',None)
        if saving:saving.join(4)
        tk.destroy()
    return '真实 Tk 扫描、预览、编解码、成品复验及失效徽标'

def prepare_recovery(root):
    t=toy(root/'data',stop_after_begin=True);dest=t.root/'independent import'
    write=W.B.write_json_new
    def miss(p,obj):
        if Path(p).name=='prepared.json':raise OSError('interrupted before receipt')
        return write(p,obj)
    with patch.object(W.B,'write_json_new',side_effect=miss):expect_fail(lambda:W.prepare(t.session,dest,log=quiet))
    assert read_json(dest/'manifest.json')['state']=='ready_for_import' and not(t.session/'prepared.json').exists()
    result=W.prepare(t.session,dest,log=quiet)
    assert W.prepared_files(t.session)==result and len(result['results'])==1
    imported=Path(result['results'][0]['path']);imported.write_bytes(b'bad')
    expect_fail(lambda:W.prepared_files(t.session))
    return '完整副本恢复登记；副本被换后拒绝打开'

def concurrent_publish(root):
    from concurrent.futures import ThreadPoolExecutor
    p=new_media(root);out=root/'out';out.mkdir();target=out/'same.m4a';fingerprint=package_digest(p)
    barrier=threading.Barrier(2)
    def compete(n):
        tmp=root/f'{n}.m4a';tone(tmp,440+100*n)
        barrier.wait(timeout=5)
        try:store.publish(out,p,target,tmp,dict(complete=True,verified_after_tag=True),fingerprint,expected_previous=None)
        except ValueError:return False
        return True
    with ThreadPoolExecutor(2) as pool:verdict=list(pool.map(compete,[0,1]))
    assert sorted(verdict)==[False,True] and len(store.rows(out))==1 and store.rows(out)[0]['audio_sha256']==digest(target)
    d=root/'replace';d.mkdir();a=d/'a';b=d/'b';a.write_bytes(b'new');b.write_bytes(b'old')
    with patch.object(RP,'recycle_path',side_effect=PermissionError('injected recycle refusal')):
        RP.replace_output(a,b)
    assert b.read_bytes()==b'new' and next(d.glob('.previous-*')).read_bytes()==b'old'
    return '两个同时发布的任务只有一个提交；提交后回收拒绝保留旧版'

def entry_points(root):
    def batch(name,*args,expected=0):
        result=subprocess.run(['cmd.exe','/d','/c',str(BASE/name),*map(str,args)],cwd=root,capture_output=True,timeout=20)
        assert result.returncode==expected,(name,result.returncode,result.stderr[-450:])
    batch('命令行.bat','probe',root/'missing',expected=1)
    invalid=root/'bad.m4p';invalid.write_bytes(b'bad')
    batch('命令行.bat','probe',invalid,expected=2)
    for name in ('启动GUI.bat','资料库合并.bat'):
        batch(name,'--smoke')
        batch(name,'--unrecognized-option',expected=2)
    empty=root/'empty'
    empty.mkdir()
    batch('启动GUI.bat','--uitest',empty,expected=1)
    info=E.selftest(log=quiet)
    assert all(c['ok'] for c in info['checks']),info
    assert E.FFMPEG.resolve().is_relative_to(BASE) and E.FFPROBE.resolve().is_relative_to(BASE)
    assert callable(E.MP.build_m4a) and E.MP.build_m4a.__module__=='dev.legacy_container'
    return '三个 BAT 真实启动、失败退出码、依赖自检、开发兼容入口'

for label,fn in [('01-export',e2e),('02-paths',paths),('03-ownership',ownership),('04-albums',album_cases),
                 ('05-retag',retag),('06-export-recovery',export_recovery),('07-cli-merge',merge_cli),
                 ('08-switch-recovery',recover_switch),('09-locks-rollback',locks_rollback),('10-rebuild',rebuild),
                 ('11-playlists',playlist_refs),('12-retire',retire),('13-desktop',selected),('14-cancel',cancellation),('15-real-gui',gui_export),('16-prepare-resume',prepare_recovery),('17-concurrent',concurrent_publish),('18-entry',entry_points)]:
    run(label,fn)
print(f'{sum(r["ok"] for r in results)}/{len(results)}',flush=True)
raise SystemExit(0 if all(r['ok'] for r in results) else 1)
