"""Prepare verified local-library audio without editing Apple's private databases.

The manifest distinguishes prepared files from application registration and device sync.
Encrypted packages are never retired merely because a copy was produced.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from uuid import uuid4

import decrypt_movpkg as E
import catalog_id as CID
from recycle_policy import recycle_path
import export_store as store
from file_state import atomic_json, identity, package_digest, digest, read_guard, operation_lock, safe_to_recycle


def write_json_new(path, data):
    atomic_json(path,data,exclusive=True)


def within(path, root):
    return Path(path).resolve().is_relative_to(Path(root).resolve())


def make_plan(output_root, source_root, *, cancel=None, log=print, linked_files=None):
    output_root, source_root = Path(output_root).resolve(), Path(source_root).resolve()
    if output_root == source_root or within(output_root, source_root) or within(source_root, output_root):
        raise ValueError('解密输出与加密源目录必须分开，不能相互包含。')
    with operation_lock(output_root/store.MANIFEST):
        store.recover(output_root)
        rows=store.rows(output_root)
    if not isinstance(rows, list) or not rows:
        raise ValueError('没有可核对的解密报告。请先导出音频。')
    seen_sources, seen_outputs, seen_ids = set(), set(), set()
    tracks = []
    for row in rows:
        E.check_cancel(cancel)
        if not store.bound(row) or row.get('verified_after_tag') is not True or row.get('complete') is not True:
            raise ValueError('需要新版完整导出的源和成品摘要及最终校验。旧版成品请保留并另选目录重新导出。')
        src, audio = Path(row['path']).resolve(), Path(row['out']).resolve()
        track_id = str((row.get('catalog') or {}).get('track_id') or '')
        if not track_id.isdecimal():
            raise ValueError(f'缺少确定的曲目 ID：{src.name}')
        linked = (linked_files or {}).get(identity(src)) or (linked_files or {}).get(str(src).casefold())
        from m4p_source import is_source
        if src.suffix.lower() not in ('.movpkg','.m4p') or not within(src, source_root) or (not is_source(src) and not linked):
            raise ValueError(f'源包不在指定目录或已不存在：{src}')
        if audio.suffix.lower() != '.m4a' or not audio.is_file() or not within(audio, output_root):
            raise ValueError(f'音频越出输出目录或已不存在：{audio}')
        if src in seen_sources or audio in seen_outputs or track_id in seen_ids:
            raise ValueError(f'发现重复对应关系：{track_id}；停止，避免替错曲目。')
        seen_sources.add(src); seen_outputs.add(audio); seen_ids.add(track_id)
        # Confirm IDs from the package, rather than trusting editable report paths.
        if is_source(src) and set(CID.extract_track_ids(src))!={int(track_id)}:
            raise ValueError(f'报告 ID 与实际源包不符：{src.name}')
        if is_source(src) and package_digest(src,cancel)!=row['source_sha256']:
            raise ValueError('导出后源文件已变化：'+src.name)
        with read_guard(audio):
            if digest(audio,cancel)!=row['audio_sha256']:
                raise ValueError('成品与导出时记录的摘要不一致：'+audio.name)

            spec = E.audio_spec(audio, cancel=cancel)
            if spec.get('codec_name') != 'alac' or not spec.get('duration'):
                raise ValueError(f'需要可识别的 ALAC 音频：{audio}')
            if abs(float(spec['duration']) - float(row['duration'])) > .15:
                raise ValueError(f'音频时长与源包不符：{audio.name}')
            if not spec.get('bits_per_raw_sample') or not spec.get('sample_rate'):
                raise ValueError(f'无法确认音频规格：{audio}')
            # iPod compatibility is dimensional; the general output quality score is
            # deliberately not used here (e.g. 8bit/96kHz is not 48kHz-compatible).
            convert = (spec['bits_per_raw_sample'] > 16 or spec['sample_rate'] > 48000
                       or spec.get('channels') != 2)
            audio_size = audio.stat().st_size
        if not is_source(src) and (not linked or not Path(linked['path']).is_file() or digest(linked['path'],cancel)!=linked['sha256']):
            raise ValueError(f'原包缺失且已有本地关联不匹配：{src.name}')
        tracks.append(dict(track_id=track_id, encrypted=str(src), audio=str(audio),
                           audio_size=audio_size, audio_sha256=row['audio_sha256'],
                           spec=spec, convert=convert,
                           source_sha256=row.get('source_sha256'),
                           registered=linked, relative=str(audio.relative_to(output_root))))
        log(f'核对 {len(tracks)}/{len(rows)}：{audio.name}')
    return dict(version=2, created=datetime.now().isoformat(), output_root=str(output_root),
                source_root=str(source_root), profile='classic-alac-16bit-max48khz', tracks=tracks,
                app_registered=False, downloaded_verified=False, device_sync_verified=False)


def run_ffmpeg(args, cancel):
    result=E.run_media(args,cancel=cancel)
    if result.returncode:
        raise RuntimeError(result.stderr[-1000:])


def prepare(plan, destination, *, cancel=None, log=print):
    from mutagen.mp4 import MP4
    destination = Path(destination).absolute()
    for root in (plan['source_root'], plan['output_root']):
        if within(destination, root) or within(root, destination):
            raise ValueError('导入目录必须与源包和原输出目录分开，不能相互包含。')
    # Never reuse a populated directory; every run has a separate recovery manifest.
    destination.mkdir(parents=True, exist_ok=False)
    if plan.get('version')!=2:raise ValueError('请重新核对新版导出清单。')
    manifest = dict(plan, destination=str(destination), state='preparing', results=[])
    write_json_new(destination / 'plan.json', plan)
    failure = None
    try:
        for row in plan['tracks']:
            E.check_cancel(cancel)
            source = Path(row['audio'])
            if source.stat().st_size != row['audio_size'] or digest(source) != row['audio_sha256']:
                raise ValueError(f'预览后音频发生变化，请重新核对：{source}')
            relative = Path(row['relative'])
            final = destination / relative
            if relative.is_absolute() or not within(final, destination):
                raise ValueError('无效的相对目标路径。')
            final.parent.mkdir(parents=True, exist_ok=True)
            temporary = final.with_name(final.stem + '.' + uuid4().hex + '.partial.m4a')
            try:
                if row['convert']:
                    rate = min(int(row['spec']['sample_rate']), 48000)
                    run_ffmpeg([str(E.FFMPEG), '-nostdin', '-n', '-v', 'error', '-i', str(source),
                                '-map', '0:a:0', '-c:a', 'alac', '-sample_fmt', 's16p',
                                '-ar', str(rate), '-ac', '2', str(temporary)], cancel)
                    # Restore all tags, including original Japanese text and cover,
                    # after ffmpeg encoding, which can discard MP4-specific atoms.
                    original, new = MP4(str(source)), MP4(str(temporary))
                    if new.tags is None:
                        new.add_tags()
                    new.tags.clear()
                    for key, value in (original.tags or {}).items():
                        new.tags[key] = value
                    new.save()
                else:
                    with source.open('rb') as src, temporary.open('xb') as dst:
                        while True:
                            E.check_cancel(cancel)
                            chunk = src.read(1024 * 1024)
                            if not chunk:
                                break
                            dst.write(chunk)
                ok, detail = E.verify_audio(temporary, cancel=cancel)
                spec = E.audio_spec(temporary, cancel=cancel)
                if (ok is not True or spec.get('codec_name') != 'alac'
                        or spec.get('bits_per_raw_sample', 99) > 16
                        or spec.get('sample_rate', 999999) > 48000
                        or spec.get('channels') != 2
                        or abs(float(spec.get('duration', 0)) - float(row['spec']['duration'])) > .1):
                    raise ValueError(f'同步音频校验失败：{source.name}：{detail}')
                if dict(MP4(str(source)).tags or {}) != dict(MP4(str(temporary)).tags or {}):
                    raise ValueError(f'转码后音乐信息或封面不一致：{source.name}')
                E.check_cancel(cancel)
                if digest(source,cancel)!=row['audio_sha256'] or (not row['convert'] and digest(temporary,cancel)!=row['audio_sha256']):
                    raise ValueError('准备期间音频内容发生变化。')
                if package_digest(row['encrypted'],cancel)!=row['source_sha256']:
                    raise ValueError('准备期间源包发生变化。')
                os.rename(temporary, final)  # Windows: refuse an existing target.
                manifest['results'].append(dict(track_id=row['track_id'], path=str(final),
                                                 sha256=digest(final), spec=spec,
                                                 converted=row['convert'], verified=True))
                log(f'准备 {len(manifest["results"])}/{len(plan["tracks"])}：{final.name}')
            finally:
                if temporary.exists():
                    safe_to_recycle(temporary)
        manifest['state'] = 'ready_for_import'
        with (destination / 'iPod Local.m3u8').open('x', encoding='utf-8-sig') as f:
            f.write('#EXTM3U\n' + '\n'.join(r['path'] for r in manifest['results']) + '\n')
    except Exception as exc:
        manifest.update(state='incomplete', error=str(exc))
        failure = exc
    finally:
        write_json_new(destination / 'manifest.json', manifest)
    if failure:
        raise failure
    return manifest


def backup_library(library, destination):
    """Cold backup only: refuse a live Apple Music process and verify every file."""
    running = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq AppleMusic.exe', '/FO', 'CSV', '/NH'],
                             capture_output=True, timeout=15,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if running.returncode or b'applemusic.exe' in running.stdout.lower():
        raise RuntimeError('请先正常退出 Apple Music，再备份资料库。')
    library, destination = Path(library).resolve(), Path(destination).absolute()
    if not library.is_dir() or library.suffix != '.musiclibrary':
        raise ValueError('请选择 Apple Music Library.musiclibrary 文件夹。')
    if within(destination, library) or within(library, destination):
        raise ValueError('备份目录不能包含资源库，也不能位于资源库内部。')
    files = [p for p in library.rglob('*') if p.is_file()]
    before = {str(p.relative_to(library)): digest(p) for p in files}
    shutil.copytree(library, destination)  # existing target is an error
    after = {str(p.relative_to(destination)): digest(p) for p in destination.rglob('*') if p.is_file()}
    if before != after or before != {str(p.relative_to(library)): digest(p) for p in library.rglob('*') if p.is_file()}:
        raise RuntimeError('备份期间文件发生变化；备份未通过校验，请勿用于恢复。')
    write_json_new(destination / 'backup-sha256.json', before)
    return dict(files=len(before), destination=str(destination), verified=True)


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    parser = argparse.ArgumentParser(description='核对并准备 Apple Music 本地音乐 / iPod classic 导入；不修改云端记录。')
    commands = parser.add_subparsers(dest='command', required=True)
    p = commands.add_parser('plan'); p.add_argument('output'); p.add_argument('source'); p.add_argument('plan')
    p = commands.add_parser('prepare'); p.add_argument('plan'); p.add_argument('destination')
    p = commands.add_parser('backup'); p.add_argument('library'); p.add_argument('destination')
    args = parser.parse_args()
    if args.command == 'plan':
        data = make_plan(args.output, args.source)
        write_json_new(args.plan, data)
        print(f'核对通过 {len(data["tracks"])} 首；需转换 {sum(r["convert"] for r in data["tracks"])} 首。')
    elif args.command == 'prepare':
        data = prepare(json.loads(Path(args.plan).read_text(encoding='utf-8')), args.destination)
        print(f'待导入 {len(data["results"])} 首；尚未验证 Apple Music 登记和设备同步。')
    else:
        print(json.dumps(backup_library(args.library, args.destination), ensure_ascii=False))


if __name__ == '__main__':
    main()
