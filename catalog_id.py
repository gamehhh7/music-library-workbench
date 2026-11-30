r"""从 .movpkg 内部提取 Apple catalog ID，并**确定性**解析出专辑元数据。

## 为什么需要它（这是本项目最重要的发现之一）

Apple Music 的离线包在 `boot.xml` / m3u8 的资源 URL 里直接写着 iTunes **trackId**：

    https://aod.itunes.apple.com/itunes-assets/HLSMusic221/v4/.../P1442174831_A1807242081_audio_en_gr4608_alac.m3u8
                                                                    ^^^^^^^^^^^ ^^^^^^^^^^^
                                                                    p-id        **trackId**

注意区分：
  · `P<id>`（如 1442174831）是 FairPlay 授权用的内部内容 ID（`skd://…/p<id>/c6`），
    **不是** iTunes catalog ID —— 拿去 `lookup` 查不到。
  · `A<id>`（如 1807242081）**就是 iTunes trackId**，`lookup?id=<它>` 直接返回
    曲名、碟号/轨号、`collectionId`、专辑名、艺人、封面 …… 全部权威信息。

于是"猜专辑"退化成"查一次 API"：
    trackId → collectionId → 专辑全部曲目/封面
实测 121/121 个包都能提取到，抽查 15 个全部与本地文件夹/文件名一致。
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

from project_paths import state_root
from file_state import atomic_json, operation_lock
CACHE_DIR = state_root() / 'cache'
LOOKUP_CACHE = CACHE_DIR / 'lookup'

# 资源 URL 里的 A<digits>；前面通常紧跟 P<digits>_
_A_STRICT = re.compile(r'_A(\d{8,12})_')
_A_LOOSE = re.compile(r'\bA(\d{8,12})\b')

_SKIP_SUFFIX = {'.frag', '.initfrag', '.img', '.mp4', '.m4s'}
_MAX_TEXT = 8 * 1024 * 1024
_MAX_RAW = 96 * 1024 * 1024


def _iter_texts(pkg: Path):
    """产出包内所有可能的文本内容（xml / m3u8 / descriptor），单文件形式直接读原始字节。"""
    pkg = Path(pkg)
    if pkg.is_file():
        try:
            size = pkg.stat().st_size
            with open(pkg, 'rb') as f:
                data = f.read(min(size, _MAX_RAW))
            yield data.decode('utf-8', errors='replace')
        except Exception:
            pass
        return
    for f in pkg.rglob('*'):
        if not f.is_file() or f.suffix.lower() in _SKIP_SUFFIX:
            continue
        try:
            if f.stat().st_size > _MAX_TEXT:
                continue
            yield f.read_text(encoding='utf-8', errors='replace')
        except Exception:
            pass


def extract_track_ids(pkg: Path) -> list[int]:
    """提取包内的候选 iTunes trackId（按出现顺序，去重）。"""
    if Path(pkg).suffix.casefold() == '.m4p':
        from m4p_source import catalog_ids
        return catalog_ids(pkg)
    strict: list[str] = []
    loose: list[str] = []
    for t in _iter_texts(pkg):
        strict += _A_STRICT.findall(t)
        if not strict:
            loose += _A_LOOSE.findall(t)
    out: list[int] = []
    for s in (strict or loose):
        v = int(s)
        if v not in out:
            out.append(v)
    return out


def _get_json(url: str, timeout: int = 60) -> dict:
    from net_state import read_url
    return json.loads(read_url(url,timeout=min(timeout,20),limit=8*1024*1024))


def lookup_by_id(idv, country: str = 'jp', entity: str = 'song', use_cache: bool = True) -> dict:
    """按 ID lookup（带磁盘缓存）。"""
    idv = str(idv)
    key = f'{country}-{idv}-{entity}.json'
    f = LOOKUP_CACHE / key
    if use_cache and f.exists():
        try:
            return json.loads(f.read_text(encoding='utf-8'))
        except Exception:
            pass
    url = f'https://itunes.apple.com/lookup?id={urllib.parse.quote(idv)}&entity={entity}&country={country}'
    data = _get_json(url)
    try:
        LOOKUP_CACHE.mkdir(parents=True, exist_ok=True)
        with operation_lock(f):atomic_json(f,data)
    except Exception:
        pass
    return data


def resolve_track(track_id: int, countries=('jp', 'us'), use_cache: bool = True) -> dict | None:
    """trackId → 该曲目的权威信息（含 collectionId / disc / track / 曲名 / 专辑名 / 艺人）。"""
    from net_state import poll
    for cc in countries:
        poll()
        try:
            data = lookup_by_id(track_id, cc, 'song', use_cache)
        except Exception:
            continue
        for it in (data.get('results') or []):
            if it.get('wrapperType') == 'track' and it.get('collectionId') and str(it.get('trackId'))==str(track_id):
                return {
                    'track_id': int(it.get('trackId') or track_id),
                    'collection_id': str(it['collectionId']),
                    'title': it.get('trackName') or '',
                    'disc': int(it.get('discNumber') or 1),
                    'track': int(it.get('trackNumber') or 0),
                    'disc_count': it.get('discCount'),
                    'track_count': it.get('trackCount'),
                    'album': it.get('collectionName') or '',
                    'artist': it.get('artistName') or '',
                    'album_artist': it.get('collectionArtistName') or it.get('artistName') or '',
                    # 下面这些字段在 track 条目上同样存在，可用于**专辑 lookup 拿不到曲目表时**
                    # 自行拼出标签所需的信息（Apple Music 独占内容常见这种情况）
                    'genre': it.get('primaryGenreName'),
                    'date': (it.get('releaseDate') or '')[:4],
                    'copyright': it.get('copyright'),
                    'artwork': it.get('artworkUrl100'),
                    'country': cc,
                }
    return None


def as_album_from_track(got: dict) -> tuple[dict, dict]:
    """把 track lookup 的结果转成 (tracks, common)，用于专辑 lookup 不返回曲目表的情况。"""
    key = (int(got.get('disc') or 1), int(got.get('track') or 0))
    tracks = {key: {
        'title': got.get('title'), 'artist': got.get('artist'),
        'album_artist': got.get('album_artist'), 'album': got.get('album'),
        'genre': got.get('genre'), 'date': got.get('date'),
        'disc': key[0], 'track': key[1],
        'disc_count': got.get('disc_count'), 'track_count': got.get('track_count'),
        'copyright': got.get('copyright'), 'trackId': got.get('track_id'),
        'collection_id': got.get('collection_id'),
    }}
    common = {
        'album': got.get('album'), 'album_artist': got.get('album_artist'),
        'genre': got.get('genre'), 'date': got.get('date'),
        'copyright': got.get('copyright'), 'track_count': got.get('track_count'),
        'collection_id': got.get('collection_id'), 'artwork': got.get('artwork'),
    }
    return tracks, common


def _resolve_package_uncached(pkg: Path, countries=('jp', 'us'), use_cache: bool = True) -> dict | None:
    """整个包 → 权威曲目信息（取第一个能解析成功的 ID）。"""
    tried = []
    for tid in extract_track_ids(pkg)[:3]:
        tried.append(tid)
        got = resolve_track(tid, countries, use_cache)
        if got:
            got['tried_ids'] = tried
            if len(tried) > 1:
                got['note'] = f'第 {len(tried)} 个候选 ID 才解析成功（试过 {tried}）'
            return got
    if tried:
        return {'error': f'包内提取到 ID {tried}，但 lookup 都失败', 'tried_ids': tried}
    return None


# 只缓存已成功的识别；以根/流 manifest 的尺寸和时间戳失效，网络失败不缓存。
import threading as _threading
import copy as _copy
_PACKAGE_CACHE = {}
_PACKAGE_LOCK = _threading.Lock()


def resolve_package(pkg: Path, countries=('jp', 'us'), use_cache: bool = True) -> dict | None:
    pkg = Path(pkg)
    if not use_cache:
        return _resolve_package_uncached(pkg, countries, False)
    try:
        manifests = [pkg] if pkg.is_file() else [pkg / 'boot.xml', *sorted(pkg.glob('*/StreamInfoBoot.xml'))]
        stamp = tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in manifests)
        key = (str(pkg.absolute()), tuple(countries), stamp)
    except OSError:
        return _resolve_package_uncached(pkg, countries, True)
    with _PACKAGE_LOCK:
        cached = _PACKAGE_CACHE.get(key)
        if cached is not None:
            return _copy.deepcopy(cached)
    result = _resolve_package_uncached(pkg, countries, True)
    if result and result.get('track_id'):
        with _PACKAGE_LOCK:
            if len(_PACKAGE_CACHE) >= 512:
                _PACKAGE_CACHE.pop(next(iter(_PACKAGE_CACHE)))
            _PACKAGE_CACHE[key] = _copy.deepcopy(result)
    return result
