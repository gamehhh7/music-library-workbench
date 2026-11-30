"""界面任务共用的纯函数；不触碰 Tk 控件或解密算法。"""
from __future__ import annotations
import csv
import hashlib
import html
import json
import os
from pathlib import Path
import xml.etree.ElementTree as ET
import export_store as store
from file_state import atomic_json, operation_lock, package_digest, ensure_separate
from project_paths import state_root
from recycle_policy import recycle_path, RecycleDirectory, replace_output


def fingerprint(folder: Path, packages: list[Path]) -> str:
    folder = Path(folder)
    value = [folder.parent.name, folder.name, sorted(p.name for p in packages)]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode('utf-8')).hexdigest()


def mapped_album(path, folder, packages):
    p = Path(path)
    if not p.exists():
        return None
    data = json.loads(p.read_text(encoding='utf-8'))
    return data.get(fingerprint(folder, packages), {}).get('album_id')


def save_album(path, folder, packages, album_id):
    p = Path(path)
    with operation_lock(p):
        data = json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}
        data[fingerprint(folder, packages)] = dict(album_id=str(album_id), folder=str(folder))
        atomic_json(p,data)


def album_for(pkg, album):
    album = album or {}
    if 'per_package' in album:
        return album['per_package'][str(Path(pkg).resolve())]
    return album


def validate_album(packages, tracks):
    import decrypt_movpkg as E
    import catalog_id as CID
    problems = []
    for p in packages:
        guess = E.MP.guess_metadata(p)
        g = CID.resolve_package(p)
        disc = (g or {}).get('disc') or guess.get('disc') or 1
        track = (g or {}).get('track') or guess.get('track')
        title = (g or {}).get('title') or guess.get('title') or ''
        found = tracks.get((disc, track))
        expected = (found or {}).get('title') or ''
        matches = bool(E._norm_txt(title)) and (E._norm_txt(title) == E._norm_txt(expected) or E._name_similar(title, expected))
        ids = CID.extract_track_ids(p)
        known=(g or {}).get('track_id') or (ids[0] if ids else None)
        if len(ids)>1 or found and known and found.get('trackId') and str(known)!=str(found['trackId']):
            raise ValueError('所选专辑曲目 ID 与源冲突：'+p.name)
        if not found or not matches:
            problems.append(p.name)
    if problems:
        raise ValueError('指定专辑的碟号/轨号/曲名不匹配：' + '、'.join(problems[:3]) +
                         '。请重新选择专辑；确需覆盖时 CLI 使用 --force-album-id。')


def output_path(pkg, out, opt, album, meta=None):
    import decrypt_movpkg as E
    album=album_for(pkg,album)
    ensure_separate(pkg,out)
    if meta is None:
        meta = E.MP.guess_metadata(pkg)
        import catalog_id as CID
        got = CID.resolve_package(pkg)
        if got:
            meta.update({k: got[k] for k in ('disc', 'track', 'title') if got.get(k)})
    dest = E.album_dest_dir(out, album, meta, opt.organize) if opt.organize not in ('off', False, None, '') else Path(out)
    if opt.disc_subdirs:
        dest /= f'Disc {meta.get("disc") or 1}'
    name = pkg.stem
    if opt.filename_format == 'disc_track_title':
        track = (album.get('tracks') or {}).get((meta.get('disc') or 1, meta.get('track')), {})
        name = f'{meta.get("disc") or 1}-{meta.get("track") or 0:02} {track.get("title") or meta.get("title") or name}'
        name = E.safe_component(name)
    final=(dest/(name+'.m4a')).resolve()
    if not final.is_relative_to(Path(out).resolve()):
        raise ValueError('输出目录越界：'+str(final))
    return final


def preview(packages, out, opt, cancel=None, log=print):
    import decrypt_movpkg as E
    from dataclasses import replace
    albums, rows = {}, []
    if opt.album_id and len({Path(p).parent for p in packages})>1 and not getattr(opt,'force_album_id',False):
        raise ValueError('一个手动专辑 ID 不能用于多个目录。')
    for pkg in packages:
        ensure_separate(pkg,out)
    for index, p in enumerate(packages, 1):
        E.check_cancel(cancel)
        if p.parent not in albums:
            albums[p.parent] = E.resolve_album(replace(opt, cover=False), p.parent, log=log)
        if p.suffix.casefold() == '.m4p':
            from m4p_source import probe
            info = probe(p)
            if not info['ok']:
                raise ValueError(info.get('error', 'M4P 无法识别'))
            estimated = info['encrypted_bytes']
        else:
            package = E.MP.open_package(p)
            stream = package.audio_stream('alac')
            if not stream.complete and not opt.frags:raise ValueError('源包未下载完整：'+p.name)
            estimated = stream.init_len + sum(segment.length for segment in stream.segments)
        rows.append(dict(source=str(p), out=str(output_path(p, out, opt, albums[p.parent])),
                         estimated_bytes=estimated,
                         source_mode='从 Apple 获取同曲最高可用版本（优先无损，需联网，输出大小以音源为准）' if p.suffix.casefold()=='.m4p' else '本地离线包'))
        if hasattr(log, 'progress'):
            log.progress(index, len(packages), f'准备输出 {index}/{len(packages)} 首 · {p.stem[:24]}')
    destinations = [os.path.normcase(os.path.abspath(row['out'])) for row in rows]
    if len(set(destinations)) != len(destinations):
        raise ValueError('多首曲目将写入同一文件。请更换目录组织或文件名格式后重试。')
    return rows, albums


def metadata_matches(path, meta, cover, embed_cover):
    """音乐信息相同就不复制/重写整个音频文件。"""
    from mutagen.mp4 import MP4
    tags = MP4(path).tags or {}
    for key, value in [('\xa9nam', meta.get('title')), ('\xa9ART', meta.get('artist')),
                       ('aART', meta.get('album_artist')), ('\xa9alb', meta.get('album')),
                       ('\xa9gen', meta.get('genre')), ('\xa9day', meta.get('date')), ('cprt', meta.get('copyright'))]:
        if value and tags.get(key) != [str(value)]:
            return False
    if meta.get('track') and list(tags.get('trkn') or []) != [(int(meta['track']), int(meta.get('track_count') or 0))]:
        return False
    if meta.get('disc') and list(tags.get('disk') or []) != [(int(meta['disc']), int(meta.get('disc_count') or 0))]:
        return False
    current = tags.get('covr') or []
    if not embed_cover:
        return not current
    return not cover or bool(current) and bytes(current[0]) == cover


def retag_one(pkg, out, opt, album, cancel=None):
    import decrypt_movpkg as E
    import catalog_id as CID
    from net_state import task_scope
    with task_scope(cancel):
        return _retag_one_impl(pkg, out, opt, album, cancel=cancel)


def _retag_one_impl(pkg, out, opt, album, cancel=None):
    import decrypt_movpkg as E
    import catalog_id as CID
    E.check_cancel(cancel)
    path = output_path(pkg, out, opt, album)
    album=load_album_cover(album_for(pkg,album),pkg.parent,opt)
    try:
        source_hash=package_digest(pkg,cancel)
        with operation_lock(Path(out)/store.MANIFEST):
            store.recover(out)
            prior=store.existing(out,pkg,path,source_hash)
        g=E.MP.guess_metadata(pkg)
        info=CID.resolve_package(pkg) or {}
        g.update({k:v for k,v in info.items() if v and k in ('disc','track','title','track_id')})
        track=(album.get('tracks') or {}).get((g.get('disc') or 1,g.get('track')))
        ids=CID.extract_track_ids(pkg)
        known=g.get('track_id') or (ids[0] if ids else None)
        if not track or len(ids)>1 or known and track.get('trackId') and str(known)!=str(track['trackId']):
            raise ValueError('专辑没有可确认的对应曲目。')
        meta=dict(track)
        meta.update({k:v for k,v in (album.get('common') or {}).items() if v and k in ('album','album_artist','copyright')})
        from shutil import copyfile
        with RecycleDirectory(dir=path.parent,prefix='.retag-') as work:
            tmp=Path(work)/'retag.m4a'
            copyfile(path,tmp)
            unchanged=not opt.lyrics and metadata_matches(tmp,meta,album.get('cover'),opt.cover)
            if not unchanged:
                E.write_tags(tmp,meta,album.get('cover') if opt.cover else None)
                if not opt.cover:
                    from mutagen.mp4 import MP4
                    tags=MP4(tmp)
                    if 'covr' in tags:
                        tags.pop('covr')
                        tags.save()
            lyrics_error=None
            if opt.lyrics:
                extra=Path(work)/'lyrics.m4a'
                copyfile(tmp,extra)
                try:
                    add_lyrics(extra,opt.wrapper,track.get('trackId') or g.get('track_id'))
                    good,detail=E.verify_audio(extra,cancel)
                    if not good:raise ValueError(detail)
                except E.TaskCancelled:raise
                except Exception as exc:lyrics_error=str(exc)
                else:tmp=extra
            good,detail=E.verify_audio(tmp,cancel)
            if good is not True:raise ValueError('写入后校验失败：'+detail)
            row=dict(prior,tagged=True,unchanged=unchanged,verified=True,verified_after_tag=True,lyrics_error=lyrics_error,verify_detail=detail)
            return store.publish(out,pkg,path,tmp,row,source_hash,require_existing=True,expected_previous=prior['audio_sha256'],cancel=cancel)
    except E.TaskCancelled:raise
    except Exception as exc:return dict(name=pkg.name,path=str(pkg),out=str(path),ok=False,reason=str(exc))


def check_tags(path):
    from mutagen.mp4 import MP4
    tags = MP4(path).tags or {}
    required = {'标题': '\xa9nam', '艺人': '\xa9ART', '专辑': '\xa9alb', '轨号': 'trkn'}
    return [name for name, key in required.items() if not tags.get(key)]


def export_report(rows, path):
    fields = ['name', 'path', 'out', 'ok', 'dims', 'verified', 'verify_detail', 'key_source', 'album_id', 'reason']
    path = Path(path)
    if path.suffix.lower() not in ('.csv','.html','.htm') or any(v.suffix.lower()=='.movpkg' for v in (path,*path.parents)):
        raise ValueError('报告须保存为独立的 CSV 或 HTML 文件。')
    if path.exists():raise FileExistsError('请为导出的报告选择新文件名。')
    if path.suffix.lower() == '.csv':
        with path.open('x', encoding='utf-8-sig', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
            writer.writeheader()
            # 防止表格软件把文件名/曲名当公式执行。
            writer.writerows({k: ("'" + str(v) if str(v).lstrip().startswith(('=', '+', '-', '@')) else v)
                              for k, v in row.items()} for row in rows)
    else:
        cells = lambda values: ''.join('<td>' + html.escape(str(v)) + '</td>' for v in values)
        text=('<!doctype html><meta charset="utf-8"><title>任务报告</title>'
                        '<style>body{font-family:system-ui}table{border-collapse:collapse}td{border:1px solid #ccc;padding:6px}</style>'
                        '<h1>任务报告</h1><table><tr>' + cells(fields) + '</tr>' +
                        ''.join('<tr>' + cells(row.get(k, '') for k in fields) + '</tr>' for row in rows) + '</table>')
        with path.open('x',encoding='utf-8') as report:report.write(text)


def ttml_to_lrc(text):
    """保留句子开始时间与逐字文本；不声称保留逐字音节轴。"""
    def seconds(value):
        if value.endswith('ms'):
            return float(value[:-2]) / 1000
        if value.endswith('s'):
            return float(value[:-1])
        result = 0.0
        for part in value.split(':'):
            result = result * 60 + float(part)
        return result
    root = ET.fromstring(text)
    lines = []
    for p in root.iter():
        if p.tag.split('}')[-1] != 'p':
            continue
        body = ''.join(p.itertext()).strip()
        if not body:
            continue
        if p.get('begin'):
            t = max(0, round(seconds(p.get('begin')) * 100))
            body = f'[{t // 6000:02}:{t // 100 % 60:02}.{t % 100:02}]' + body
        lines.append(body)
    return '\n'.join(lines)


def add_lyrics(path, wrapper, track_id):
    import urllib.request
    import urllib.parse
    from mutagen.mp4 import MP4
    if not track_id:
        raise ValueError('没有 trackId，无法抓取歌词；请检查包内 catalog ID。')
    url = wrapper.rstrip('/') + '/lyrics?' + urllib.parse.urlencode({'adamId': str(track_id)})
    from net_state import read_url
    data=json.loads(read_url(url,timeout=30,limit=4*1024*1024))
    if data.get('code') != 0 or not (data.get('data') or {}).get('lyrics'):
        raise ValueError('wrapper 未返回歌词：' + str(data.get('msg', '无歌词')))
    lyrics = ttml_to_lrc(data['data']['lyrics'])
    if not lyrics:
        raise ValueError('歌词为空，保留原歌词。')
    media = MP4(path)
    media['\xa9lyr'] = [lyrics]
    media.save()
    return lyrics


def save_task_report(out, results, kind):
    return store.history(out,results,kind)


def load_album_cover(album, folder, opt, log=print):
    if not opt.cover or album.get('cover') or album.get('_cover_checked'):
        return album
    if 'per_package' in album:
        return dict(album,per_package={k:load_album_cover(v,folder,opt,log) for k,v in album['per_package'].items()},_cover_checked=True)
    import decrypt_movpkg as E
    try:
        local=Path(folder)/'cover.jpg'
        if opt.prefer_local_cover and local.is_file():
            cover=E.normalize_cover(local.read_bytes(),opt.cover_size)
        else:
            url=E.artwork_url(album.get('common') or {},opt.cover_size)
            if not url:return dict(album,_cover_checked=True)
            cache=state_root()/'cache'/'covers'/(hashlib.sha256(url.encode()).hexdigest()+'.jpg')
            with operation_lock(cache):
                if cache.exists():cover=cache.read_bytes()
                else:
                    cover=E.normalize_cover(E.fetch_bytes(url),opt.cover_size)
                    cache.parent.mkdir(parents=True,exist_ok=True)
                    with RecycleDirectory(dir=cache.parent,prefix='.cover-') as work:
                        tmp=Path(work)/'cover.jpg'
                        tmp.write_bytes(cover)
                        replace_output(tmp,cache)
        return dict(album,cover=cover,_cover_checked=True)
    except (OSError,ValueError,TimeoutError) as exc:
        log('封面暂不可用：'+str(exc))
        return dict(album,cover=None,_cover_checked=True)


def quick_probe_package(path):
    """扫描只读取 manifest/init；完整分片与音频验证由检查/导出任务负责。"""
    import decrypt_movpkg as E
    if Path(path).suffix.casefold() == '.m4p':
        from m4p_source import probe
        return probe(path)
    try:
        package = E.MP.open_package(path)
        stream = package.audio_stream('alac')
        if not stream.init_path:
            raise ValueError('缺少音轨初始化数据')
        raw = (package.root / (stream.directory or stream.stream_id) / stream.init_path).read_bytes()
        init, _ = E.V3MP4.parse_init(raw)
        track = init.tracks.get(1) or next(iter(init.tracks.values()))
        return dict(ok=True, dims=E.alac_dims(track.decoder_params), codec=track.codec,
                    duration=sum(s.duration for s in stream.segments),
                    encrypted_bytes=stream.init_len+sum(s.length for s in stream.segments), complete=stream.complete)
    except Exception as exc:
        return dict(ok=False,error=str(exc))
