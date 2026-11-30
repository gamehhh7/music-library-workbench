"""Bind final audio bytes to their source and keep batch history separate."""
from pathlib import Path
from datetime import datetime
import os
import uuid
from file_state import atomic_json, digest, ensure_separate, identity, operation_lock, package_digest, read_json, safe_to_recycle
from recycle_policy import replace_output

MANIFEST = '_decrypt-report.json'
INTENT = '.movpkg-export-commit.json'
SCHEMA = 2
_UNSET=object()


def rows(root):
    p = Path(root) / MANIFEST
    if not p.exists():
        return []
    data = read_json(p)
    if not isinstance(data,list) or any(not isinstance(x,dict) for x in data):
        raise ValueError('导出清单格式错误，请保留原清单并核对。')
    return data


def bound(row):
    return (row.get('schema') == SCHEMA and row.get('ok') is True and not row.get('sample')
            and bool(row.get('source_sha256')) and bool(row.get('audio_sha256')))


def existing(root, source, target, source_hash, *, check_file=True):
    source_key, target_key = identity(source), identity(target)
    match = [r for r in rows(root) if r.get('out') and identity(r['out']) == target_key and bound(r)]
    if len(match)!=1 or identity(match[0]['path'])!=source_key:
        raise ValueError('目标已有文件但无法证明属于这首曲目，请选择新的输出目录或文件名：' + str(target))
    row = match[0]
    if row['source_sha256'] != source_hash or check_file and digest(target) != row['audio_sha256']:
        raise ValueError('已有成品或源已变化，请保留现场并重新导出到独立目录。')
    return row


def record(root, row):
    p = Path(root) / MANIFEST
    old = rows(root)
    legacy = [r for r in old if not bound(r)]
    if legacy:
        history(root, legacy, 'legacy')
    source_key, out_key = identity(row['path']), identity(row['out'])
    kept = [r for r in old if bound(r) and identity(r['path']) != source_key and identity(r['out']) != out_key]
    kept.append(row)
    atomic_json(p,kept)


def recover(root):
    root=Path(root)
    p=root/INTENT
    if not p.exists():
        return
    txn=read_json(p)
    row=txn['new']
    final=Path(row['out']).resolve()
    if not final.is_relative_to(root.resolve()) or not bound(row):
        raise ValueError('导出事务记录损坏，请保留现场。')
    current=digest(final) if final.is_file() else None
    if current==row['audio_sha256']:
        record(root,row)
    elif current!=txn['previous']:
        raise ValueError('中断后的成品无法匹配新旧摘要，请保留文件并核对：'+str(final))
    safe_to_recycle(p)
    if p.exists():
        raise OSError('已保留导出事务记录，待回收服务恢复后重试：'+str(p))


def publish(root, source, final, temporary, row, source_hash, *, require_existing=False, expected_previous=_UNSET, cancel=None):
    root,source,final=map(lambda p:Path(p).resolve(),(root,source,final))
    ensure_separate(source,root)
    if not final.is_relative_to(root):
        raise ValueError('输出路径越界。')
    audio_hash=digest(temporary,cancel)
    with operation_lock(root/MANIFEST):
        recover(root)
        if package_digest(source,cancel)!=source_hash:
            raise ValueError('导出期间源文件变化，未提交成品。')
        previous=None
        if final.exists():
            previous=existing(root,source,final,source_hash)['audio_sha256']
        elif require_existing:
            raise FileNotFoundError(final)
        if expected_previous is not _UNSET and previous!=expected_previous:
            raise ValueError('准备期间成品被另一任务更新，请重新读取。')
        committed=dict(row,schema=SCHEMA,ok=True,path=str(source),out=str(final),out_bytes=Path(temporary).stat().st_size,
                       source_sha256=source_hash,audio_sha256=audio_hash)
        atomic_json(root/INTENT,dict(previous=previous,new=committed),exclusive=True)
        replace_output(temporary,final)
        record(root,committed)
        safe_to_recycle(root/INTENT)
    return committed


def history(root, result, kind):
    stamp=datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'-'+uuid.uuid4().hex[:8]
    p=Path(root)/'reports'/(stamp+'-'+kind+'.json')
    atomic_json(p,result,exclusive=True)
    return p


def check_report(path, root, sources):
    if not path:
        return
    p=Path(path).resolve()
    if p == (Path(root)/MANIFEST).resolve():
        return
    if p.exists():raise ValueError('自定义报告路径已存在，请使用新文件名。')
    if p.suffix.casefold()!='.json' or p.name.casefold() in (INTENT,MANIFEST,'_library-links.json'):
        raise ValueError('运行报告必须使用独立的 .json 文件。')
    for s in sources:
        ensure_separate(s,p)
        if p==Path(s).resolve() or (p.exists() and Path(s).is_file() and os.path.samefile(p,s)):
            raise ValueError('报告路径与源文件重合。')


def batch_report(path,root,results,kind):
    history(root,results,kind)
    if path and Path(path).resolve()!=(Path(root)/MANIFEST).resolve():
        atomic_json(path,results,exclusive=True)
