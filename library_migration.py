"""Register local media, then attach it to existing library identities without duplicates.

Apple Music must perform media registration. This module uses those real records
as media descriptors; it does not invent asset IDs or deduplicate by song titles.
"""
from __future__ import annotations
import argparse
from collections import Counter
from contextlib import contextmanager, ExitStack, nullcontext
from pathlib import Path
import json
import os
import shutil
import struct
import subprocess
import sys
from datetime import datetime
import library_bridge as B
import library_db_candidate as C
import music_library as M
from recycle_policy import recycle_path, replace_with_backup
from file_state import assert_no_reparse, atomic_json, digest, identity, operation_lock, package_digest, read_guard, read_json, safe_to_recycle
from uuid import uuid4


def require_closed():
    for name in ('AppleMusic.exe','AppleDevices.exe'):
        p=subprocess.run(['tasklist','/FI','IMAGENAME eq '+name,'/FO','CSV','/NH'],
                         capture_output=True,timeout=15,
                         creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if p.returncode or name.lower().encode('ascii') in p.stdout.lower():
            raise ValueError('请先正常退出 Apple Music 和 Apple Devices，再执行此步骤。')


def make_plan(database,output,source,*,cancel=None,log=print):
    require_closed()
    digest_before=B.digest(database)
    library=M.records(database)
    linkfile=Path(output)/'_library-links.json'
    links=read_json(linkfile) if linkfile.is_file() else {}
    linked={}
    indexed={t.data['id']:t for t in library['tracks']}
    for key,row in links.get(identity(database),{}).items():
        rec=indexed.get(row['actual_id'])
        if rec and rec.data.get('filepath') and identity(rec.data['filepath'])==identity(row['path']) and Path(row['path']).is_file() and digest(row['path'],cancel)==row['sha256']:
            linked[identity(key)]=row


    plan=B.make_plan(output,source,cancel=cancel,log=log,linked_files=linked)
    if B.digest(database)!=digest_before:raise ValueError('资料库在核对期间变化，请重试。')
    return plan


def begin(database,plan,session,*,cancel=None,log=print):
    require_closed()
    database=Path(database).resolve();session=Path(session).absolute()
    if database.drive.casefold()!=session.drive.casefold():raise ValueError('任务与资料库须位于同一磁盘，请先更换任务目录。')
    if B.within(session,database.parent) or B.within(database,session):
        raise ValueError('任务目录必须与 Apple Music 资料库目录分开。')
    for root in (plan['source_root'],plan['output_root']):
        if B.within(session,root) or B.within(root,session):
            raise ValueError('任务目录不能与源包、原音频目录相互包含。')
    if plan.get('version')!=2:raise ValueError('需要从新版导出记录生成合并计划。')
    certified=make_plan(database,plan['output_root'],plan['source_root'],cancel=cancel,log=lambda *a:None)
    authority={identity(r['encrypted']):r for r in certified['tracks']}
    for r in plan['tracks']:
        if authority.get(identity(r['encrypted']))!=r:raise ValueError('合并计划与导出凭据不符，请重新核对。')
    initial_hash=B.digest(database)
    library=M.records(database)
    if any(len(t.header)!=376 for t in library['tracks']):
        raise ValueError('尚未验证的资料库记录版本，保留原文件并停止。')
    by_path={}
    for track in library['tracks']:
        if track.data.get('filepath'):
            key=identity(track.data['filepath'])
            by_path.setdefault(key,[]).append(track)
    def unique_record(path):
        matches=by_path.get(identity(path),[])
        if len(matches)>1:raise ValueError('同一路径已有多个原条目，无法唯一关联：'+str(path))
        return matches[0] if matches else None
    pending=[];already=[];seen=set()
    for row in plan['tracks']:
        B.E.check_cancel(cancel)
        audio=Path(row['audio'])
        if B.digest(audio)!=row['audio_sha256']:raise ValueError('解密音频已变化，请重新核对。')
        original=unique_record(row['encrypted'])
        if original is None:
            linked=row.get('registered') or {}
            original=unique_record(linked['path']) if linked.get('path') else None
            if original and original.data['id']==linked.get('actual_id') and digest(original.data['filepath'],cancel)==linked['sha256']:
                already.append(dict(original_id=original.data['id'],path=original.data['filepath']))
                log('已关联，跳过：'+audio.name)
                continue


            raise ValueError('没有确定对应的原条目：'+str(row['encrypted']))
        if original.data['id'] in seen:raise ValueError('一个原条目对应了多个文件，停止。')
        seen.add(original.data['id'])
        package=Path(row['encrypted'])
        from m4p_source import is_source
        if not is_source(package) or set(B.CID.extract_track_ids(package))!={int(row['track_id'])}:
            raise ValueError('源包或曲目 ID 发生变化，停止。')
        if package_digest(package,cancel)!=row.get('source_sha256'):
            raise ValueError('源内容已变化，请重新导出。')
        pending.append(dict(row,original_id=original.data['id']))
        log(f'原条目核对 {len(pending)+len(already)}/{len(plan["tracks"])}：{audio.name}')
    B.E.check_cancel(cancel)
    # Publish the complete session directory in a single same-volume rename.
    # A crash before publication leaves the requested session pathname available.
    session.parent.mkdir(parents=True,exist_ok=True)
    with operation_lock(session):
        if session.exists():
            raise FileExistsError('任务目录已存在，请恢复已有任务或选择新目录：'+str(session))
        staging=session.with_name('.movpkg-session-'+uuid4().hex)
        staging.mkdir()
        try:
            before=staging/'before.musicdb'
            with database.open('rb') as src,before.open('xb') as dst:
                shutil.copyfileobj(src,dst)
                dst.flush()
                os.fsync(dst.fileno())
            if B.digest(before)!=initial_hash or B.digest(database)!=initial_hash:
                raise ValueError('资料库在读取期间变化，请重试。')
            data=dict(version=2,database=str(database),before_sha256=initial_hash,
                      before_ids=[t.data['id'] for t in library['tracks']],
                      already_linked=already,plan=dict(plan,tracks=pending),created=datetime.now().isoformat(),
                      note='保留原条目的收藏、播放次数和歌单引用。设备同步需单独验证。')
            B.write_json_new(staging/'session.json',data)
            B.E.check_cancel(cancel)
            staging.rename(session)
        except BaseException:
            if staging.exists():safe_to_recycle(staging)
            raise

    return data


def prepared_files(session, *, cancel=None):
    session=Path(session)
    data=read_json(session/'prepared.json')
    verified_preparation(data,read_json(session/'session.json')['plan'],cancel)
    return data


def verified_preparation(manifest,plan,cancel=None):
    destination=Path(manifest['destination']).resolve()
    if manifest['state']!='ready_for_import' or read_json(destination/'manifest.json')!=manifest or manifest['tracks']!=plan['tracks']:
        raise ValueError('导入副本清单未完整提交。')
    if not manifest['results'] or len(manifest['results'])!=len(plan['tracks']):raise ValueError('准备的曲目数量不符。')
    for row,item in zip(plan['tracks'],manifest['results']):
        path=Path(item['path']).resolve()
        if not B.within(path,destination) or not path.is_file() or not item.get('verified') or item['track_id']!=row['track_id'] or digest(path,cancel)!=item['sha256']:
            raise ValueError('导入副本发生变化：'+str(path))


def prepare(session,destination,*,cancel=None,log=print):
    session=Path(session).resolve()
    with operation_lock(session):
        plan=read_json(session/'session.json')['plan']
        if not plan['tracks']:raise ValueError('所有曲目都已关联。')
        if (session/'prepared.json').exists():return prepared_files(session,cancel=cancel)
        journal=session/'prepare-journal.json'
        prior=read_json(journal) if journal.exists() else None
        destination=Path(destination).resolve()
        if prior:
            previous=Path(prior['destination'])
            if (previous/'manifest.json').exists():
                record=read_json(previous/'manifest.json')
                if record.get('state')=='ready_for_import':
                    verified_preparation(record,plan,cancel)
                    B.write_json_new(session/'prepared.json',record)
                    return record
            if destination==previous and destination.exists():
                destination=previous.with_name(previous.name+'-'+uuid4().hex[:8])
        elif destination.exists():raise FileExistsError(destination)
        atomic_json(journal,dict(destination=str(destination)))
        result=B.prepare(plan,destination,cancel=cancel,log=log)
        B.write_json_new(session/'prepared.json',result)
        return result


def system_indexes(library):
    roles={}
    ids=set()
    for p in library['playlists']:
        header=p.header
        key=p.data['id']
        if key in ids:raise ValueError('歌单持久 ID 重复。')
        ids.add(key)
        if len(header)!=368:raise ValueError('此版本的系统歌单结构尚未支持。')
        role='master' if header[44]==1 and header[79]==0 else {4:'music',65:'downloaded'}.get(header[79])
        if role:
            if role in roles:raise ValueError('系统索引重复，停止。')
            roles[role]=key
    if set(roles)!={'master','music','downloaded'}:raise ValueError('无法唯一识别音乐和已下载索引。')
    return roles


def build_candidate(session,*,cancel=None,log=print):
    session=Path(session).resolve()
    with operation_lock(session):
        live=read_json(session/'session.json')['database']
        with operation_lock(live):
            return _build_candidate(session,cancel=cancel,log=log)


def _build_candidate(session,*,cancel,log):
    require_closed()
    session=Path(session);state=json.loads((session/'session.json').read_text(encoding='utf-8'))
    if any((session/name).exists() for name in ('installed.json','registered-before-apply.musicdb','rollback-journal.json','rollback.json')):
        raise ValueError('已切换资料库，请先恢复或回退。')
    journal=session/'install-journal.json'
    if journal.exists():
        j=read_json(journal)
        live=Path(state['database'])
        old=session/'registered-before-apply.musicdb'
        stage=Path(j['staged'])
        if (session/'installed.json').exists() or old.exists() or not live.is_file() or digest(live)==j['candidate_sha256']:
            raise ValueError('已切换资料库，请先恢复或回退。')
        if identity(j['live'])!=identity(live) or stage.parent!=live.parent or not stage.name.startswith('Movpkg-') or not stage.name.endswith('.staged.musicdb'):
            raise ValueError('暂存位置异常。')
        if stage.exists():recycle_path(stage)
        journal.rename(session/('superseded-'+uuid4().hex+'.json'))
    manifest=json.loads((session/'prepared.json').read_text(encoding='utf-8'))
    if manifest['state']!='ready_for_import':raise ValueError('音频准备尚未完成。')
    if not manifest['results'] or len(manifest['results'])!=len(state['plan']['tracks']):
        raise ValueError('准备清单数量与合并任务不一致。')
    before=M.records(session/'before.musicdb')
    if B.digest(session/'before.musicdb')!=state['before_sha256']:
        raise ValueError('合并前资料库快照已变化，停止。')
    database=Path(state['database']);source_hash=B.digest(database);library=M.records(database)
    original_ids=set(state['before_ids']);tracks={t.data['id']:t for t in library['tracks']}
    if len(tracks)!=len(library['tracks']) or len(original_ids)!=len(state['before_ids']):
        raise ValueError('资料库中有重复的持久 ID，停止。')
    if not original_ids.issubset(tracks):raise ValueError('导入期间原曲目记录被移除，停止。')
    new_ids=set(tracks)-original_ids
    if len(new_ids)!=len(manifest['results']):
        raise ValueError(f'本次需登记 {len(manifest["results"])} 首，目前检测到 {len(new_ids)} 个新增条目。若刚导入，请等待 Apple Music 完成，再正常退出后重试；不要重复导入整个目录。')
    donors={}
    for record_id in new_ids:
        B.E.check_cancel(cancel)
        record=tracks[record_id];path=Path(record.data.get('filepath',''))
        if not path.is_file() or path.suffix.casefold()!='.m4a':raise ValueError('新增条目没有可用的本地音频。')
        if record.data.get('favorite') or record.data.get('play_count'):raise ValueError('新增条目已被收藏或播放，保留并停止。')
        checksum=B.digest(path)
        if checksum in donors:raise ValueError('新增文件存在完全相同的副本，无法唯一对应。')
        donors[checksum]=record
    originals={t.data['id']:t for t in before['tracks']}
    replacements=[];linked=[];used=set();added_dates={}
    for row,result in zip(state['plan']['tracks'],manifest['results']):
        B.E.check_cancel(cancel)
        if row['track_id']!=result['track_id']:raise ValueError('准备清单的曲目顺序不符。')
        donor=donors.get(result['sha256'])
        if donor is None:raise ValueError('找不到已登记的音频：'+row['audio'])
        if donor.data['id'] in used:raise ValueError('登记条目重复对应。')
        used.add(donor.data['id']);original=tracks[row['original_id']]
        baseline=originals[row['original_id']]
        # Native saves rewrite string/asset indexes and internal track fields in
        # every record. Keep the CURRENT record verbatim except media descriptors;
        # comparing its opaque bytes with the pre-import snapshot is invalid.
        # Identity is the stable persistent ID plus the original source path.
        expected_path=identity(row['encrypted'])
        for record in (baseline,original):
            if (len(record.header)!=376 or not record.data.get('filepath')
                    or identity(record.data['filepath'])!=expected_path):
                raise ValueError('原条目的文件关联已变化，无法安全合并：'+original.data.get('title',''))
        media={}
        for k,v in donor.blocks:media.setdefault(k,v)
        if any(k not in media for k in (1,6,67,11)):raise ValueError('本地媒体登记格式不受支持。')
        done=set();parts=[]
        for kind,block in original.blocks:
            if kind in (1,6,67,11) and kind not in done:
                replacement=bytearray(media[kind])
                if kind==1:
                    for offset in (112,156,160):
                        if offset==112 and M.u32(block,offset)==0:
                            # Playlist-only songs have no library admission date.
                            # Keep the real native import date so Songs can show it.
                            added_dates[original.data['id']]=M.u32(replacement,offset)
                            continue
                        replacement[offset:offset+4]=block[offset:offset+4]
                block=bytes(replacement);done.add(kind)
            parts.append(block)
        if done!={1,6,67,11}:raise ValueError('原条目缺少必需的媒体区块。')
        header=bytearray(original.header)
        struct.pack_into('<I',header,8,len(header)+sum(map(len,parts)))
        replacements.append((original.offset,original.end,bytes(header)+b''.join(parts)))
        linked.append(dict(original_id=original.data['id'],temporary_id=donor.data['id'],
                           path=donor.data['filepath'],sha256=result['sha256'],encrypted=row['encrypted'],track_id=row['track_id']))
        log(f'关联方案 {len(linked)}/{len(manifest["results"])}：'+original.data.get('title',''))
    if used!=new_ids:raise ValueError('有新增条目未被使用，拒绝清理。')
    for record_id in new_ids:
        record=tracks[record_id];replacements.append((record.offset,record.end,b''))
    # Every original user-playlist reference remains attached to its original ID.
    system=system_indexes(before)
    if system_indexes(library)!=system:raise ValueError('系统索引身份在导入后发生变化。')
    expected_playlists={}
    donor_to_original={r['temporary_id']:r['original_id'] for r in linked}
    for playlist in library['playlists']:
        expected_ids=list(playlist.data['tracks'])
        removed=[b for k,b in playlist.blocks if k==206 and M.pid(b,40) in new_ids]
        if not removed:
            expected_playlists[playlist.data['id']]=dict(playlist.data)
            continue
        if playlist.data['id'] not in system.values():
            raise ValueError('本次新增条目已进入用户歌单，拒绝自动清理。')
        parts=[];expected_ids=[];present=set(playlist.data['tracks'])-new_ids;size=count=0
        for kind,block in playlist.blocks:
            if kind==206 and M.pid(block,40) in new_ids:
                original_id=donor_to_original[M.pid(block,40)]
                if original_id in present:
                    size+=len(block);count+=1
                    continue
                # An original can live only in a user playlist. Retain the
                # native donor's system-index entry under the surviving ID.
                reference=bytearray(block)
                reference[40:48]=bytes.fromhex(original_id)[::-1]
                block=bytes(reference);present.add(original_id)
            parts.append(block)
            if kind==206:expected_ids.append(M.pid(block,40))
        h=bytearray(playlist.header)
        for offset,amount in ((8,size),(12,count),(16,count)):
            struct.pack_into('<I',h,offset,M.u32(h,offset)-amount)
        replacements.append((playlist.offset,playlist.end,bytes(h)+b''.join(parts)))
        expected_playlists[playlist.data['id']]=dict(playlist.data,tracks=expected_ids)
    raw=bytearray(library['raw']);deltas={}
    # All track records share a parent; find each parent's position once.
    track_parent=C.parent_section(raw,library['tracks'][0].offset,library['tracks'][-1].end)
    playlist_parent=C.parent_section(raw,library['playlists'][0].offset,library['playlists'][-1].end)
    track_master=track_parent+M.u32(raw,track_parent+4)
    if raw[track_master:track_master+4]!=b'ltma':raise ValueError('未知的曲目主区块。')
    struct.pack_into('<I',raw,track_master+8,len(original_ids))
    playlist_start=library['playlists'][0].offset
    for start,end,replacement in replacements:
        parent=track_parent if start<playlist_start else playlist_parent
        deltas[parent]=deltas.get(parent,0)+len(replacement)-(end-start)
    for parent,delta in deltas.items():struct.pack_into('<I',raw,parent+8,M.u32(raw,parent+8)+delta)
    for start,end,replacement in sorted(replacements,reverse=True):raw[start:end]=replacement
    candidate=session/('candidate-'+datetime.now().strftime('%H%M%S-%f')+'.musicdb')
    with candidate.open('xb') as f:f.write(C.encode(library['header'],raw))
    verified=M.records(candidate);after={t.data['id']:t for t in verified['tracks']}
    if set(after)!=original_ids:raise ValueError('关联后原 ID 集合不一致。')
    changed={r['original_id'] for r in linked}
    for record in library['tracks']:
        if record.data['id'] in new_ids:continue
        current=after[record.data['id']]
        if record.data['id'] not in changed:
            if record.header!=current.header or record.blocks!=current.blocks:raise ValueError('非目标曲目发生变化。')
        else:
            if record.header[:8]!=current.header[:8] or record.header[12:]!=current.header[12:]:raise ValueError('原条目身份字段发生变化。')
            for key in ('id','favorite','play_count','date_added','title','artist','album','composer'):
                expected=added_dates.get(record.data['id'],record.data.get(key)) if key=='date_added' else record.data.get(key)
                if expected!=current.data.get(key):raise ValueError('原条目音乐信息发生变化：'+key)
    if set(expected_playlists)!={p.data['id'] for p in verified['playlists']}:
        raise ValueError('合并后歌单集合未能完整保留。')
    for playlist in verified['playlists']:
        if expected_playlists.get(playlist.data['id'])!=playlist.data:raise ValueError('当前歌单内容未能完整保留。')
    if B.digest(database)!=source_hash:raise ValueError('资料库在读取期间变化，停止。')
    checks=dict(database=str(database),source_sha256=source_hash,candidate=str(candidate),candidate_sha256=B.digest(candidate),
                linked=linked,tracks=len(after),playlists=len(verified['playlists']),
                original_ids_preserved=True,playlists_preserved=True,temporary_records_removed=len(new_ids),
                preserves_current_records=True,
                native_playback_verified=False,device_sync_verified=False)
    atomic_json(session/'candidate-checks.json',checks)
    return checks


def verify(session,*,cancel=None,log=print):
    require_closed()
    session=Path(session).resolve()
    with operation_lock(session):
        if (session/'rollback.json').exists():raise ValueError('本次关联已回退。')
        checks=json.loads((session/'candidate-checks.json').read_text(encoding='utf-8'))
        if not(session/'installed.json').exists() or (session/'rollback-journal.json').exists():raise ValueError('关联尚未完成或正在回退，请先恢复切换。')
        database=Path(checks['database']).resolve()
        with operation_lock(database):
            return _verify_locked(session,checks,database,cancel=cancel,log=log)


def _verify_locked(session,checks,database,*,cancel=None,log=print):
    first_hash=B.digest(database)
    library=M.records(database);records={t.data['id']:t for t in library['tracks']}
    before=M.records(session/'before.musicdb');originals={t.data['id']:t for t in before['tracks']}
    identity_changes=_native_identity_changes(session,checks,originals,records)
    if not {identity_changes.get(i,i) for i in originals}.issubset(records):raise ValueError('部分原条目缺失，停止清理。')
    results=[]
    if len(records)!=len(library['tracks']):raise ValueError('资料库内持久 ID 不唯一。')
    candidate=Path(checks['candidate'])
    if digest(candidate)!=checks['candidate_sha256']:raise ValueError('候选快照已变化。')
    baseline=M.records(candidate)
    roles=system_indexes(baseline)
    if system_indexes(library)!=roles:raise ValueError('系统歌单身份已变化。')
    system={p.data['id']:p.data['tracks'] for p in library['playlists'] if p.data['id'] in roles.values()}
    selected={r['original_id'] for r in checks['linked']}
    current_ids={identity_changes.get(i,i) for i in selected}
    lists={p.data['id']:p for p in library['playlists']}
    for p in baseline['playlists']:
        if p.data['id'] in roles.values():continue
        expected=[identity_changes.get(i,i) for i in p.data['tracks'] if i in selected]
        live_list=lists.get(p.data['id'])
        actual=[i for i in live_list.data['tracks'] if i in current_ids] if live_list else []
        if actual!=expected:raise ValueError('原条目的用户歌单引用或次序变化：'+p.data.get('name',''))
    previous={t.data['id']:t.data for t in baseline['tracks']}
    source_paths={Path(row['encrypted']).resolve() for row in checks['linked']}
    file_references=Counter()
    for track in library['tracks']:
        B.E.check_cancel(cancel)
        filename=track.data.get('filepath')
        if not filename:
            continue
        registered_path=Path(filename).resolve()
        if registered_path in source_paths or any(parent in source_paths for parent in registered_path.parents):
            raise ValueError('仍有其他库条目引用该源，停止回收。')
        file_references[registered_path]+=1


    for row in checks['linked']:
        B.E.check_cancel(cancel)
        if row['temporary_id'] in records:raise ValueError('本次临时登记条目仍然存在。')
        actual_id=identity_changes.get(row['original_id'],row['original_id'])
        if len(system)!=3 or any(refs.count(actual_id)!=1 for refs in system.values()):
            raise ValueError('原条目尚未完整进入音乐及已下载索引，请先修复索引后再清理源文件。')
        record=records[actual_id].data
        old=previous[row['original_id']]
        if old.get('favorite')!=record.get('favorite') or int(record.get('play_count') or 0)<int(old.get('play_count') or 0):
            raise ValueError('原收藏或播放次数未保留。')
        path=Path(record.get('filepath',''))
        if not path.is_file() or path.suffix.casefold()!='.m4a' or B.digest(path)!=row['sha256']:
            raise ValueError('原条目没有指向核验过的合并音频：'+str(path))
        if file_references[path.resolve()]!=1:raise ValueError('多个条目指向同一关联音频。')
        spec=B.E.audio_spec(path,cancel)
        if spec.get('codec_name')!='alac' or 'hls' in record.get('kind','').casefold():
            raise ValueError('原条目仍未识别为本地 ALAC：'+str(path))
        if not any(k==1 for k,b in records[actual_id].blocks):
            raise ValueError('原条目缺少媒体登记信息。')
        results.append(dict(original_id=row['original_id'],actual_id=actual_id,path=str(path),spec=spec,verified=True))
        log(f'关联验证 {len(results)}/{len(checks["linked"])}：{path.name}')
    if B.digest(database)!=first_hash:raise ValueError('验证期间资料库发生变化，请重试。')
    result=dict(ok=True,tracks=results,temporary_duplicates_remaining=0,device_sync_verified=False,
                database_sha256=first_hash,candidate_sha256=checks['candidate_sha256'])
    state=read_json(session/'session.json')
    linkfile=Path(state['plan']['output_root'])/'_library-links.json'
    with operation_lock(linkfile):
        all_links=read_json(linkfile) if linkfile.exists() else {}
        by_source=all_links.setdefault(identity(database),{})
        for row,actual in zip(checks['linked'],results):
            by_source[identity(row['encrypted'])]=dict(path=actual['path'],actual_id=actual['actual_id'],sha256=row['sha256'])
        atomic_json(linkfile,all_links)
    B.write_json_new(session/('verification-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.json'),result)
    return result


def _native_identity_changes(session,checks,originals,records):
    """Accept only explicitly recorded, verified native library promotions."""
    path=Path(session)/'native-identity-changes.json'
    if not path.exists():return {}
    rows=json.loads(path.read_text(encoding='utf-8'));allowed={r['original_id']:r for r in checks['linked']};mapping={}
    for row in rows:
        old,new=row['from'],row['to']
        if (old not in allowed or old in records or new not in records or new in mapping.values()
                or old in mapping or row['audio_sha256']!=allowed[old]['sha256']):
            raise ValueError('原生入库身份变更记录不匹配，停止。')
        for field in ('title','artist','album','favorite','play_count'):
            if originals[old].data.get(field)!=records[new].data.get(field):
                raise ValueError('原生入库后音乐信息不一致：'+field)
        mapping[old]=new
    return mapping


def _file_hash(path):
    return digest(path) if path.is_file() else None


def _switch(session,live,source,old_hash,new_hash,action,cancel=None,protect=None):
    B.E.check_cancel(cancel)
    name='install' if action=='install' else 'rollback'
    journal=session/(name+'-journal.json')
    receipt=session/('installed.json' if name=='install' else 'rollback.json')
    previous=session/('registered-before-apply.musicdb' if name=='install' else 'before-rollback.musicdb')
    if session.drive.casefold()!=live.drive.casefold():raise ValueError('任务目录须与资料库位于同一磁盘。')
    if not B.within(source,session) or digest(source)!=new_hash:raise ValueError('快照或候选发生变化。')
    if receipt.exists():
        if _file_hash(live)!=new_hash:raise ValueError('操作已提交，此后资料库发生变化，请使用验证功能。')
        return read_json(receipt)
    if journal.exists():
        j=read_json(journal)
        if (j.get('original_sha256'),j.get('candidate_sha256'),identity(j['live']),identity(j['previous']))!=(old_hash,new_hash,identity(live),identity(previous)):
            raise ValueError('中断日志与当前操作不符，请保留现场。')
        stage=Path(j['staged'])
        if stage.parent!=live.parent or stage==live or not stage.name.endswith('.staged.musicdb'):raise ValueError('暂存位置异常。')
    else:
        if _file_hash(live)!=old_hash:raise ValueError('活动资料库已变化，请重新生成方案。')
        stage=live.with_name('Movpkg-'+uuid4().hex+'.staged.musicdb')
        B.write_json_new(journal,dict(live=str(live),previous=str(previous),staged=str(stage),original_sha256=old_hash,candidate_sha256=new_hash))
    actual=_file_hash(live)
    if actual is None and _file_hash(previous)==old_hash:
        os.rename(previous,live)
        actual=old_hash
    if actual==old_hash:
        if previous.exists():raise ValueError('旧备份及活动库同时存在，保留现场。')
        if stage.exists() and digest(stage)!=new_hash:recycle_path(stage)
        if not stage.exists():
            with source.open('rb') as src,stage.open('xb') as dst:
                shutil.copyfileobj(src,dst)
                dst.flush()
                os.fsync(dst.fileno())
        if digest(stage)!=new_hash:raise ValueError('暂存库摘要不符。')
        B.E.check_cancel(cancel)
        require_closed()
    elif actual!=new_hash or _file_hash(previous)!=old_hash:
        raise ValueError('活动资料库与尚未完成的切换记录不一致，保留现场。')

    # ReplaceFileW moves the open old handle to the backup. Guard the new
    # live file separately, and release the backup before using it to compensate.
    with ExitStack() as old_guard:
        old_guard.enter_context(read_guard(live, allow_rename=True))
        if _file_hash(live)!=actual:
            raise ValueError('切换前资料库又有修改，保留所有文件。')
        with (protect() if protect else nullcontext()) as verify_sources:
            if actual==old_hash:
                replace_with_backup(stage,live,previous)
            old_guard.close()
            with read_guard(live, allow_rename=True):
                if _file_hash(live)!=new_hash or _file_hash(previous)!=old_hash:
                    raise ValueError('切换后新旧摘要不符，保留文件和日志。')
                if verify_sources:
                    try:
                        verify_sources()
                    except (ValueError,OSError):
                        # Directory additions can bypass a guard on existing members.
                        # Undo only our own verified switch; the moved-out live version is retained.
                        if _file_hash(live)==new_hash and _file_hash(previous)==old_hash:
                            failed=session/('rejected-rollback-'+uuid4().hex+'.musicdb')
                            replace_with_backup(previous,live,failed)
                        raise
                result=dict(ok=True,live=str(live),sha256=new_hash,restored_sha256=new_hash if name=='rollback' else None,
                            previous=str(previous),audio_files_touched=False)
                B.write_json_new(receipt,result)
                return result


def apply(session,*,cancel=None):
    require_closed()
    session=Path(session).resolve()
    with operation_lock(session):
        if (session/'rollback-journal.json').exists():
            raise ValueError('当前任务已进入回退阶段。')
        checks=read_json(session/'candidate-checks.json')
        live=Path(checks['database']).resolve()
        with operation_lock(live):
            _switch(session,live,Path(checks['candidate']),checks['source_sha256'],checks['candidate_sha256'],'install',cancel)
            _verify_locked(session,checks,live,cancel=cancel,log=lambda *a:None)
    return checks


def _source_matches(path,row,cancel=None):
    from m4p_source import is_source
    if not is_source(path) or package_digest(path,cancel)!=row['source_sha256'] or set(B.CID.extract_track_ids(path))!={int(row['track_id'])}:
        raise ValueError('源内容或曲目 ID 已变化，请核对或从回收站恢复原件：'+str(path))


def _rollback_paths(session, tracks):
    # Inspect the full batch before moving any returned recycle-bin items.
    sources=[]
    for row in tracks:
        src=Path(row['encrypted'])
        txn=session/('retire-'+row['original_id']+'.json')
        current=src
        if txn.is_file():
            rec=read_json(txn)
            stage=Path(rec['stage'])
            if (stage.parent!=src.parent or not stage.name.startswith('.retire-')
                    or not stage.name.endswith(src.name) or identity(rec.get('source',''))!=identity(src)
                    or rec.get('sha256')!=row['source_sha256']):
                raise ValueError('源归位记录与计划不符。')
            if stage.exists():
                if src.exists():raise ValueError('原位置和暂存位置都有文件，请先核对。')
                current=stage
        _source_matches(current,row)
        sources.append((current,src,row))
    return sources


@contextmanager
def _protect_rollback(session,tracks,live,old_hash):
    moves=[]
    try:
        entries=_rollback_paths(session,tracks)
        for current,src,row in entries:
            if current!=src:
                os.rename(current,src)
                moves.append((current,src,row))
        with ExitStack() as guards:
            for _,src,row in entries:
                guards.enter_context(read_guard(src))
                assert_no_reparse(src)
                if src.is_dir():
                    for member in src.rglob('*'):
                        guards.enter_context(read_guard(member))
            def check_all():
                for _,src,row in entries:
                    _source_matches(src,row)
            check_all()
            yield check_all
    except BaseException:
        # A missing receipt after a completed switch is resumable. Only undo
        # renames while the live database still points to the pre-rollback media.
        if _file_hash(live)==old_hash:
            for stage,src,row in reversed(moves):
                if not stage.exists() and src.exists():
                    try:
                        _source_matches(src,row)
                        os.rename(src,stage)
                    except (ValueError,OSError) as exc:
                        import warnings
                        warnings.warn('回退中断，源文件保留原位待核对：'+str(src)+' '+str(exc),RuntimeWarning)
        raise


def rollback(session):
    require_closed()
    session=Path(session).resolve()
    with operation_lock(session):
        state=read_json(session/'session.json')
        checks=read_json(session/'candidate-checks.json')
        live=Path(state['database']).resolve()
        with operation_lock(live):
            if not (session/'installed.json').exists():raise ValueError('安装尚未提交。')
            tracks=state['plan']['tracks']
            _rollback_paths(session,tracks)
            old_hash=checks['candidate_sha256']
            return _switch(session,live,session/'before.musicdb',old_hash,state['before_sha256'],'rollback',
                           protect=lambda:_protect_rollback(session,tracks,live,old_hash))


def _was_recycled(path):
    import recycle_policy as rp
    if rp.AUDIT.exists():
        with rp.AUDIT.open(encoding='utf-8') as f:
            for line in f:
                try:
                    event=json.loads(line)
                    if event.get('action')=='recycle' and identity(event['path'])==identity(path):return True
                except (ValueError,KeyError):continue
    # Windows v2 Recycle Bin records also survive interruption before our log append.
    import struct
    bin_root=Path(path.anchor)/'$Recycle.Bin'
    for user_bin in bin_root.glob('S-*'):
        try:
            for info in user_bin.glob('$I*'):
                try:
                    raw=info.read_bytes()
                    if len(raw)>=28 and struct.unpack_from('<Q',raw)[0]==2:
                        n=struct.unpack_from('<I',raw,24)[0]
                        original=raw[28:28+2*n].decode('utf-16le').rstrip(chr(0))
                        if original and identity(original)==identity(path):return True
                except (OSError,UnicodeError,ValueError):continue
        except PermissionError:continue
    return False


def recycle_sources(session,*,cancel=None,log=print):
    session=Path(session).resolve()
    with operation_lock(session):
        if not (session/'installed.json').is_file() or (session/'rollback.json').exists():
            raise ValueError('当前任务没有有效的安装回执。')
        checks=read_json(session/'candidate-checks.json')
        state=read_json(session/'session.json')
        live=Path(checks['database']).resolve()
        with operation_lock(live),read_guard(live):
            return _retire_locked(session,checks,state,live,cancel,log)


def _retire_locked(session,checks,state,live,cancel,log):
    indexed={r['original_id']:r for r in state['plan']['tracks']}
    results=[]
    if (session/'rollback-journal.json').exists():raise ValueError('任务已回退或正在回退。')
    pending=[]
    for row in checks['linked']:
        r=indexed[row['original_id']]
        src=Path(row['encrypted'])
        if identity(src)!=identity(r['encrypted']) or not B.within(src,state['plan']['source_root']):raise ValueError('源路径越界。')
        txn=session/('retire-'+row['original_id']+'.json')
        item=read_json(txn) if txn.exists() else dict(phase='intent',source=str(src),stage=str(src.with_name('.retire-'+uuid4().hex+'-'+src.name)),sha256=r['source_sha256'])
        stage=Path(item['stage'])
        if stage.parent!=src.parent or not stage.name.startswith('.retire-') or not stage.name.endswith(src.name) or item['sha256']!=r['source_sha256'] or identity(item['source'])!=identity(src):raise ValueError('回收日志与源不符。')
        if item['phase']=='recycled':
            if src.exists() or stage.exists():raise ValueError('已回收路径重新出现文件，保留该文件。')
            results.append(dict(original_id=row['original_id'],recycled=str(src),skipped=True))
            continue
        if not src.exists() and not stage.exists():
            if item['phase']!='staged' or not _was_recycled(stage):raise ValueError('找不到源或可验证的回收记录，请先检查回收站。')
            atomic_json(txn,dict(item,phase='recycled'))
            results.append(dict(original_id=row['original_id'],recycled=str(src),skipped=True))
            continue
        if item['phase']=='staged' and src.exists() and not stage.exists() and _was_recycled(stage):
            raise ValueError('已回收路径重新出现文件，保留新文件。')
        if stage.exists() and src.exists():raise ValueError('原位置有新文件，保留两份供核对。')
        _source_matches(stage if stage.exists() else src,r,cancel)
        pending.append((row,r,src,stage,txn,item))
    if not pending:return results
    require_closed()
    verified=_verify_locked(session,checks,live,cancel=cancel,log=log)
    actual={r['original_id']:r['path'] for r in verified['tracks']}
    for row,r,src,stage,txn,item in pending:
        B.E.check_cancel(cancel)
        with read_guard(actual[row['original_id']]):
            if digest(actual[row['original_id']],cancel)!=row['sha256']:raise ValueError('关联音频已变化。')
            if not txn.exists():B.write_json_new(txn,item)
            if src.exists():os.rename(src,stage)
            try:
                require_closed()
                assert_no_reparse(stage)
                with ExitStack() as guards:
                    for member in ([stage] if stage.is_file() else [p for p in stage.rglob('*') if p.is_file()]):
                        guards.enter_context(read_guard(member,allow_rename=True))
                    _source_matches(stage,r,cancel)
                    atomic_json(txn,dict(item,phase='staged'))
                    B.E.check_cancel(cancel)
                # The shell requires all descendant handles closed for directory recycling.
                # The verified object now has a transaction-specific name on the same volume.
                recycle_path(stage,missing_ok=False)
            except BaseException:
                if stage.exists() and not src.exists():os.rename(stage,src)
                raise
            atomic_json(txn,dict(item,phase='recycled'))
        results.append(dict(original_id=row['original_id'],recycled=str(src),skipped=False))
        log('已回收：'+str(src))
    return results


def main():
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8',errors='replace')
    p=argparse.ArgumentParser(description='保留原 Apple Music 条目并关联本地 ALAC；操作前退出两款 Apple 应用。')
    sub=p.add_subparsers(dest='command',required=True)
    a=sub.add_parser('scan');a.add_argument('database');a.add_argument('output');a.add_argument('source');a.add_argument('session')
    a=sub.add_parser('begin');a.add_argument('database');a.add_argument('plan');a.add_argument('session')
    a=sub.add_parser('prepare');a.add_argument('session');a.add_argument('destination')
    for name in ('candidate','apply','verify','rollback','recycle-sources'):
        a=sub.add_parser(name);a.add_argument('session')
    a=p.parse_args()
    if a.command=='scan':
        plan=make_plan(a.database,a.output,a.source)
        r=begin(a.database,plan,a.session);print('待处理',len(r['plan']['tracks']),'已关联',len(r['already_linked']))
    elif a.command=='begin':r=begin(a.database,json.loads(Path(a.plan).read_text(encoding='utf-8')),a.session);print('待处理',len(r['plan']['tracks']),'已关联',len(r['already_linked']))
    elif a.command=='prepare':r=prepare(a.session,a.destination);print('准备完成',len(r['results']))
    elif a.command=='candidate':r=build_candidate(a.session);print('关联方案通过；移除临时登记条目',r['temporary_records_removed'])
    elif a.command=='apply':r=apply(a.session);print('原条目关联已应用；设备同步仍需实测。')
    elif a.command=='verify':r=verify(a.session);print('关联验证通过',len(r['tracks']))
    elif a.command=='rollback':r=rollback(a.session);print('已恢复合并前库记录，音频文件保留。')
    else:
        r=recycle_sources(a.session)
        print('源文件已移入回收站',sum(not row.get('skipped') for row in r),'此前已回收',sum(bool(row.get('skipped')) for row in r))


if __name__=='__main__':main()
