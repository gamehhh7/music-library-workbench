"""Generate a small synthetic musicdb and unprotected test tones for the review."""
from pathlib import Path
from types import SimpleNamespace
import json, shutil, struct, subprocess, sys, threading, traceback
HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(HERE))
import catalog_id as CID
import decrypt_movpkg as E
import library_bridge as B
import library_migration as W
import library_db_candidate as C
import music_library as M
import recycle_policy as RP
import ui_support as U
from mutagen.mp4 import MP4
from unittest.mock import patch
quiet = lambda *args, **kw: None

KEEP, DONOR, OTHER = 0x101, 0x202, 0x303
SID = 123456789
NAMES = ('####!####', '音乐', '已下载', '我的歌单')
def pid(i):
    return f'{i:016X}'
def field(data, offset, value, fmt='I'):
    struct.pack_into('<'+fmt, data, offset, value)
def record(tag,size):
    rec=bytearray(size);rec[:4]=tag;field(rec,4,size);return rec
def boma(kind, size=36):
    rec=record(b'boma',size);field(rec,8,size);field(rec,12,kind);return rec
def string(kind,text):
    v=str(text).encode('utf-8');rec=boma(kind,36+len(v));field(rec,20,2);field(rec,24,len(v));rec[36:]=v;return rec
def finish(header, blocks):
    field(header,8,len(header)+sum(map(len,blocks)));field(header,12,len(blocks));return bytes(header)+b''.join(blocks)
def track(i,path,fav,plays):
    h=record(b'itma',376);field(h,16,i,'Q');h[62]=2 if fav else 0
    field(h,84,1,'H');field(h,160,1,'H')
    meta=boma(1,324);field(meta,112,42);field(meta,176,1000);field(meta,316,10000)
    count=boma(23,40);field(count,32,plays)
    return finish(h,[meta,string(2,'Toy song'),string(3,'Toy album'),string(4,'Toy artist'),
                     string(6,'Local ALAC' if path.suffix.lower()=='.m4a' else 'HLS'),
                     string(67,path),string(11,path.as_uri()),count])
def playlist(i,name,refs):
    h=record(b'lpma',368);field(h,30,i,'Q');field(h,16,len(refs))
    if i==10:h[44]=1
    if i==11:h[79]=4
    if i==12:h[79]=65
    blocks=[string(200,name)]
    for r in refs:
        ref=boma(206,48);ref[20:24]=b'ipfa';field(ref,40,r,'Q');blocks.append(ref)
    return finish(h,blocks)
def section(tag, entries):
    master=record(tag,12);field(master,8,len(entries))
    parent=record(b'hsma',16);field(parent,8,len(parent)+len(master)+sum(map(len,entries)))
    return bytes(parent)+bytes(master)+b''.join(entries)
def native_bytes(rows,lists):
    header=record(b'hfma',160);field(header,84,0)
    raw=section(b'ltma',[track(*row) for row in rows])+section(b'lPma',[playlist(i+10,n,refs) for i,(n,refs) in enumerate(lists)])
    return C.encode(header,raw)
def tone(path,hz,seconds=1):
    path.parent.mkdir(parents=True,exist_ok=True)
    subprocess.run([str(E.FFMPEG),'-nostdin','-n','-v','error','-f','lavfi','-i',f'sine=frequency={hz}:duration={seconds}',
                    '-ac','2','-ar','48000','-c:a','alac','-f','mp4',str(path)],check=True)
def putjson(path,obj):
    path.write_text(json.dumps(obj,ensure_ascii=False,indent=2),encoding='utf-8')
def read(path):
    return json.loads(path.read_text(encoding='utf-8'))
def toy(root, *, swapped=False, duplicate_list=False, for_apply=False, stop_after_begin=False):
    root.mkdir(parents=True); raw=root/'sources';pkg=raw/'01 Toy.movpkg';pkg.mkdir(parents=True)
    (pkg/'boot.xml').write_text('_A123456789_audio',encoding='utf-8');(pkg/'piece.frag').write_bytes(b'original sound source')
    output=root/'exports';audio=output/'01 Toy.m4a';tone(audio,440)
    exported_hash=B.digest(audio)
    row=dict(name=pkg.name,path=str(pkg),out=str(audio),ok=True,verified_after_tag=True,verified=True,duration=1,catalog={'track_id':SID})
    import export_store as store
    from file_state import package_digest
    row.update(schema=2,complete=True,source_sha256=package_digest(pkg),audio_sha256=B.digest(audio))
    store.record(output,row)
    if swapped:
        other=root/'wrong.m4a';tone(other,880);RP.replace_output(other,audio)
    session=root/'session';lib=root/'library'/'Library.musicdb';lib.parent.mkdir()
    base_lists=[(name,[KEEP]) for name in NAMES]
    reg_lists=[(name,[KEEP,DONOR] if j<3 else [KEEP]) for j,name in enumerate(NAMES)]
    if duplicate_list:
        base_lists[2]=(NAMES[2],[])
        reg_lists[2]=(NAMES[2],[])
        base_lists.append(('已下载',[]))
        reg_lists.append(('已下载',[DONOR]))
    lib.write_bytes(native_bytes([(KEEP,pkg,True,7)],base_lists))
    plan=W.make_plan(lib,output,raw,log=quiet);W.begin(lib,plan,session,log=quiet)
    if stop_after_begin:return SimpleNamespace(session=session,root=root,lib=lib,pkg=pkg,audio=audio)
    prepared=W.prepare(session,root/'import',log=quiet)
    imported=Path(prepared['results'][0]['path'])
    lib.write_bytes(native_bytes([(KEEP,pkg,True,7),(DONOR,imported,False,0)],reg_lists))
    checks=W.build_candidate(session,log=quiet)
    if not for_apply: W.apply(session)
    return SimpleNamespace(root=root,raw=raw,pkg=pkg,output=output,audio=audio,initial_audio=exported_hash,
        session=session,lib=lib,imported=imported,checks=checks,row=row,reg_lists=reg_lists)

def pkg(root,name='01 Song.movpkg'):
    p=root/name;p.mkdir(parents=True);return p
def plain_package(root,high_resolution=False):
    p=pkg(root/'source')
    master=root/'clear-fragmented.mp4'
    subprocess.run([str(E.FFMPEG),'-nostdin','-n','-v','error','-f','lavfi','-i','sine=frequency=440:duration=6',
                    '-ar','96000' if high_resolution else '48000','-ac','2','-c:a','alac','-sample_fmt','s32p' if high_resolution else 's16p','-movflags','+frag_keyframe+empty_moov+default_base_moof',
                    '-frag_duration','1000000',str(master)],check=True)
    raw=master.read_bytes();parts=[];cursor=0
    while cursor<len(raw):
        length,tag=struct.unpack_from('>I4s',raw,cursor);assert length>0
        parts.append((tag,raw[cursor:cursor+length]));cursor+=length
    init=b''.join(b for t,b in parts if t in (b'ftyp',b'moov'));segments=[]
    for i,(t,b) in enumerate(parts):
        if t==b'moof':
            assert parts[i+1][0]==b'mdat'
            segments.append(b+parts[i+1][1])
    sub=p/'A';sub.mkdir();(sub/'init.mp4').write_bytes(init)
    meta=[]
    for i,b in enumerate(segments):
        (sub/f'{i}.frag').write_bytes(b)
        meta.append(f'<SEG SeqNum="{i}" PATH="{i}.frag" Len="{len(b)}" Dur="{6/len(segments)}"/>')
    (p/'boot.xml').write_text('<Root><Stream ID="A" Path="A"/></Root>',encoding='utf-8')
    (sub/'StreamInfoBoot.xml').write_text('<Root><Complete>YES</Complete><MediaPlaylist><NetworkURL>sample_alac.m3u8</NetworkURL></MediaPlaylist><MediaInitializationSegments><ISEG PATH="init.mp4" Len="'+str(len(init))+'"/></MediaInitializationSegments><MediaSegments>'+''.join(meta)+'</MediaSegments></Root>',encoding='utf-8')
    return p,len(segments)
