"""M4P source adapter: identify locally, reacquire the same catalog song from Apple.

This does NOT decrypt legacy drms/itun files. The existing streaming FairPlay
engine processes the highest advertised stereo rendition instead (ALAC first).
"""
from __future__ import annotations
import hashlib
import json
import re
import struct
import urllib.parse
import urllib.request
import threading
import time
from dataclasses import dataclass
from pathlib import Path

SOURCE_SUFFIXES = {'.movpkg', '.m4p'}
_AUTH_LOCK = threading.Lock()
_PUBLIC_TOKEN = ('', 0.)


def is_source(path):
    p = Path(path)
    return (p.suffix.casefold() == '.movpkg' and p.exists()
            or p.suffix.casefold() == '.m4p' and p.is_file())


def catalog_ids(path):
    from mutagen.mp4 import MP4
    p = Path(path)
    if p.suffix.casefold() != '.m4p' or not p.is_file():
        return []
    values = MP4(p).get('cnID') or []
    return list(dict.fromkeys(int(v) for v in values if isinstance(v, int) and v > 0))


def file_digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def probe(path):
    from mutagen.mp4 import MP4
    p = Path(path)
    result = dict(path=str(p), name=p.name, ok=False, source_type='m4p',
                  processing_mode='apple_catalog_reacquire', encrypted_bytes=p.stat().st_size)
    try:
        media = MP4(p)
        ids = catalog_ids(p)
        if len(ids) != 1:
            raise ValueError('M4P 缺少唯一的 Apple 歌曲 ID，不能安全获取对应音源')
        result.update(ok=True, codec='AAC / M4P（联网获取同曲最高可用版本）',
                      duration=media.info.length, catalog_id=ids[0], complete=True,
                      stream='M4P', kind='aac', scheme='itun (从 Apple 重新获取同曲)',
                      iv_size=0, crypt_bb=0, skip_bb=0,
                      dims=None, fragments=0, samples=0, segments=0, tiling_ok=None,
                      key_uris=[], key_uri_used='', streams=[],
                      status_hint='联网获取 Apple 最高可用版本')
    except Exception as exc:
        result['error'] = str(exc)
    return result


def metadata(path):
    from mutagen.mp4 import MP4
    p = Path(path); tags = MP4(p).tags or {}
    def text(k):
        v = tags.get(k)
        return str(v[0]) if v else None
    track = (tags.get('trkn') or [(0, 0)])[0][0]
    disc = (tags.get('disk') or [(0, 0)])[0][0]
    return {k: v for k, v in dict(title=text('©nam'), artist=text('©ART'),
             album=text('©alb'), track=track or None, disc=disc or None).items() if v}


def attributes(line):
    """HLS attribute lists can contain commas inside quoted CODECS values."""
    return {m[1]: (m[2][1:-1] if m[2].startswith('"') else m[2])
            for m in re.finditer(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line)}


def _apple_url(url):
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or '').lower()
    if (u.scheme != 'https' or u.username or u.password
            or not any(host == d or host.endswith('.' + d) for d in ('apple.com', 'mzstatic.com'))):
        raise ValueError('音源地址不是受支持的 Apple HTTPS 地址')
    return url


class _AppleRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _apple_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, *, byte_range=None, cancel=None, max_bytes=512 * 1024 * 1024):
    import decrypt_movpkg as E
    _apple_url(url)
    headers = {'User-Agent': 'AppleCoreMedia/1.0', 'Accept-Encoding': 'identity'}
    if byte_range:
        length, start = byte_range
        if length <= 0 or start < 0 or length > max_bytes:
            raise ValueError('无效或过大的 HLS 字节区间')
        headers['Range'] = f'bytes={start}-{start + length - 1}'
    E.check_cancel(cancel)
    opener = urllib.request.build_opener(_AppleRedirect())
    with opener.open(urllib.request.Request(url, headers=headers), timeout=30) as response:
        _apple_url(response.url)
        if byte_range:
            length, start = byte_range
            if response.status != 206 or not re.fullmatch(
                    rf'bytes {start}-{start + length - 1}/(?:\d+|\*)',
                    response.headers.get('Content-Range', '')):
                raise ValueError('Apple 音源未返回请求的完整字节区间')
        chunks = []; total = 0
        while True:
            E.check_cancel(cancel)
            chunk = response.read(1024 * 1024)
            if not chunk: break
            total += len(chunk)
            if total > max_bytes: raise ValueError('音源超过单文件读取上限')
            chunks.append(chunk)
    data = b''.join(chunks)
    if byte_range and len(data) != byte_range[0]:
        raise ValueError('Apple 音源字节区间不完整')
    return data


def choose_lossless(text, base_url):
    """Return the highest advertised stereo ALAC rendition, without AAC fallback."""
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    candidates = []
    for i, line in enumerate(lines):
        if line.startswith('#EXT-X-MEDIA:'):
            a = attributes(line)
            if a.get('TYPE') != 'AUDIO' or not a.get('URI'): continue
            uri = a['URI']
        elif line.startswith('#EXT-X-STREAM-INF:'):
            a = attributes(line)
            if i + 1 >= len(lines) or lines[i + 1].startswith('#'): continue
            uri = lines[i + 1]
        else: continue
        hint = ' '.join(a.get(k, '') for k in ('CODECS', 'GROUP-ID', 'AUDIO', 'NAME')).lower()
        if 'alac' not in hint or any(x in hint for x in ('atmos', 'binaural', 'ec-3', 'ac-3')): continue
        if a.get('CHANNELS', '2').split('/')[0] != '2': continue
        if 'surround' in hint: continue
        numbers = [int(x) for x in re.findall(r'\d+', hint)]
        rate = max([n for n in numbers if 8000 <= n <= 384000] or [0])
        bits = max([n for n in numbers if n in (16, 24, 32)] or [0])
        bandwidth = int(a.get('AVERAGE-BANDWIDTH') or a.get('BANDWIDTH') or 0)
        candidates.append(((rate, bits, bandwidth), urllib.parse.urljoin(base_url, uri), a))
    if not candidates: raise ValueError('Apple 未提供可识别的立体声 ALAC 音源；未降级为 AAC')
    _, url, attrs = max(candidates, key=lambda x: x[0])
    _apple_url(url)
    return url, attrs


def choose_best(text, base_url):
    try:
        return (*choose_lossless(text, base_url), 'alac')
    except ValueError as exc:
        if '未提供可识别' not in str(exc): raise
    lines=[x.strip() for x in text.splitlines() if x.strip()]; choices=[]
    for i,line in enumerate(lines):
        if not line.startswith('#EXT-X-STREAM-INF:') or i+1>=len(lines) or lines[i+1].startswith('#'):continue
        attrs=attributes(line);codec=attrs.get('CODECS','').lower()
        if 'mp4a' not in codec or any(x in codec for x in ('avc','hvc','ec-3','ac-3')):continue
        if attrs.get('CHANNELS','2').split('/')[0]!='2':continue
        hint=attrs.get('AUDIO','').lower()
        if any(x in hint for x in ('binaural','surround','atmos')):continue
        rate=int(attrs.get('AVERAGE-BANDWIDTH') or attrs.get('BANDWIDTH') or 0)
        choices.append((rate,urllib.parse.urljoin(base_url,lines[i+1]),attrs))
    if not choices:raise ValueError('Apple 未提供支持的立体声 ALAC 或 AAC 音源')
    _,url,attrs=max(choices,key=lambda x:x[0]);_apple_url(url)
    return url,attrs,'aac'


def _cached_music_token(opt):
    """Use the existing local wrapper session; never print or copy credentials."""
    import decrypt_movpkg as E
    host=(urllib.parse.urlsplit(opt.wrapper).hostname or '').lower()
    if host not in ('127.0.0.1','localhost','::1'):
        raise ValueError('远程解密服务需提供 HLS 音源；不读取本机账号代替远程账号')
    base=Path(opt.wrapper_dir) if opt.wrapper_dir else E.HERE/'wrapper-lite'
    direct=base/'data'/'MUSIC_TOKEN'
    if direct.is_file():
        if direct.stat().st_size>65536:raise ValueError('登录缓存大小异常')
        data=direct.read_bytes()
    else:
        image=base/'qemu'/'data.img'
        if not image.is_file():
            raise ValueError('需要已有服务登录缓存，才能查询 Apple 最高可用 AAC 音源')
        from wrapper_session import read_music_token
        data=read_music_token(image)
    if not 8<=len(data)<=65536:raise ValueError('解密服务尚未保存有效登录状态')
    token=data.decode('utf-8').strip()
    if '\n' in token or '\r' in token:raise ValueError('登录缓存格式异常')
    return token


def apple_asset_master(catalog_id, opt, *, cancel=None):
    """Apple's authenticated asset API supplies an HLS alternative to old M4P URLs."""
    import decrypt_movpkg as E
    global _PUBLIC_TOKEN
    E.check_cancel(cancel)
    with _AUTH_LOCK:
        token,stamp=_PUBLIC_TOKEN
        if not token or time.monotonic()-stamp>1800:
            home=fetch('https://music.apple.com/',cancel=cancel,max_bytes=8*1024*1024).decode('utf-8')
            script=re.search(r'/(assets/index[~-][^/\"]+\.js)',home)
            if not script:raise ValueError('Apple 网页接口已变化，未找到公开客户端配置')
            js=fetch('https://music.apple.com'+script.group(0),cancel=cancel,max_bytes=24*1024*1024).decode('utf-8')
            found=re.search(r'"(eyJ[A-Za-z0-9\-_]+\.eyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+)"',js)
            if not found:raise ValueError('Apple 网页接口已变化，无法读取公开客户端凭据')
            token=found.group(1);_PUBLIC_TOKEN=(token,time.monotonic())
        music_token=_cached_music_token(opt)
    params=urllib.parse.urlencode(dict(id=str(catalog_id),kind='song',includeLicenseUrls='true',hlsEncryption='CBC',hlsProfile='enhancedHls'))
    req=urllib.request.Request('https://amp-api.music.apple.com/v1/play/assets?'+params,
        headers={'Authorization':'Bearer '+token,'Cookie':'media-user-token='+music_token,
                 'Origin':'https://music.apple.com','User-Agent':'Mozilla/5.0'})
    E.check_cancel(cancel)
    from net_state import read_response
    try:
        deadline = time.monotonic() + 30
        with urllib.request.urlopen(req, timeout=30) as response:
            data = json.loads(read_response(response, deadline, 4 * 1024 * 1024).decode('utf-8'))
    except E.TaskCancelled:
        raise
    except Exception as exc:
        raise ValueError('Apple 音源查询失败，请检查服务登录状态：' + type(exc).__name__) from exc
    urls=[x.get('url') for x in data.get('results',{}).get('assets',[]) if x.get('url')]
    if len(urls)!=1:raise ValueError('Apple 未返回唯一的对应歌曲 HLS 音源')
    return _apple_url(urls[0])


def _range(value, uri, ends):
    pieces = value.split('@')
    if len(pieces) == 2: start = int(pieces[1])
    elif len(pieces) == 1 and uri in ends: start = ends[uri]
    else: raise ValueError('HLS 隐式字节区间没有前序位置')
    length = int(pieces[0]); ends[uri] = start + length
    return length, start


def assemble_playlist(text, base_url, *, cancel=None, log=print):
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    if '#EXTM3U' not in lines or '#EXT-X-ENDLIST' not in lines:
        raise ValueError('Apple 音源不是完整的点播播放列表')
    parts = []; ends = {}; pending_range = None; duration = 0.; segments = 0; keys = []
    for line in lines:
        if line.startswith('#EXT-X-KEY:'):
            a = attributes(line)
            if a.get('METHOD') not in ('SAMPLE-AES', 'NONE'):
                raise ValueError('不支持的 Apple 音源加密方式')
            uri = a.get('URI', '')
            if uri.startswith('skd://') and uri not in keys: keys.append(uri)
        elif line.startswith('#EXT-X-MAP:'):
            if parts: raise ValueError('音源中途切换初始化数据，保留源文件并停止')
            a = attributes(line); uri = urllib.parse.urljoin(base_url, a['URI'])
            bounds = _range(a['BYTERANGE'], uri, ends) if a.get('BYTERANGE') else None
            parts.append(fetch(uri, byte_range=bounds, cancel=cancel))
        elif line.startswith('#EXT-X-BYTERANGE:'): pending_range = line.split(':', 1)[1]
        elif line.startswith('#EXTINF:'): duration += float(line.split(':', 1)[1].split(',')[0])
        elif not line.startswith('#'):
            uri = urllib.parse.urljoin(base_url, line)
            bounds = _range(pending_range, uri, ends) if pending_range else None
            pending_range = None
            parts.append(fetch(uri, byte_range=bounds, cancel=cancel)); segments += 1
            if sum(map(len, parts)) > 512 * 1024 * 1024: raise ValueError('单曲音源体积过大')
            if segments % 20 == 0: log(f'    已获取 Apple 音源 {segments} 个分段')
    if len(parts) < 2 or not segments or duration <= 0 or not keys or pending_range:
        raise ValueError('Apple 音源不完整或缺少 FairPlay 信息')
    return b''.join(parts), keys, duration, segments


@dataclass
class Prepared:
    raw: bytes
    key_uri: str
    stats: dict


def prepare(path, opt, *, cancel=None, log=print):
    import decrypt_movpkg as E
    p = Path(path); info = probe(p)
    if not info['ok']: raise ValueError(info['error'])
    if not opt.wrapper: raise ValueError('M4P 需要已登录的解密服务，才能从 Apple 获取同曲音源')
    E.check_cancel(cancel)
    url = opt.wrapper.rstrip('/') + '/m3u8?' + urllib.parse.urlencode({'adamId': str(info['catalog_id'])})
    from net_state import read_url
    try:
        result = json.loads(read_url(url,timeout=60,limit=4*1024*1024))
    except E.TaskCancelled:
        raise
    except Exception as exc:
        raise RuntimeError('获取 Apple 音源失败；请检查解密服务 /m3u8 接口及账号状态：' + type(exc).__name__) from exc
    if isinstance(result, dict) and result.get('code') not in (0, None):
        raise ValueError('Apple 音源查询失败；错误码 ' + str(result.get('code')))
    data = result.get('data', result) if isinstance(result, dict) else result
    base = ''
    if isinstance(data, dict):
        base = data.get('url') or data.get('m3u8Url') or data.get('m3u8_url') or ''
        text = data.get('m3u8') or data.get('playlist') or base
    else: text = data
    if not isinstance(text, str): raise ValueError('解密服务返回了无法识别的音源信息')
    if text.startswith('https://'):
        base = text
        if urllib.parse.urlsplit(base).path.lower().endswith(('.m4p','.m4a','.aac','.mp4')):
            base=apple_asset_master(info['catalog_id'],opt,cancel=cancel)
        text = fetch(base, cancel=cancel, max_bytes=4*1024*1024).decode('utf-8-sig')
    # An inline master without a base is accepted only with absolute URIs.
    # Never invent a CDN base for relative resources.
    media_url, attrs, selected_codec = choose_best(text, base)
    log('    M4P：从 Apple 获取最高可用立体声 '+selected_codec.upper()+'，再按当前音质设置导出')
    if selected_codec=='aac':log('    此歌曲 ID 当前只提供 AAC；转为 ALAC 不会提高原始音质')
    media = fetch(media_url, cancel=cancel, max_bytes=4*1024*1024).decode('utf-8-sig')
    raw, keys, duration, segments = assemble_playlist(media, media_url, cancel=cancel, log=log)
    init, _ = E.V3MP4.parse_init(raw)
    tracks = list(init.tracks.values()) if init else []
    if len(tracks) != 1 or tracks[0].codec != selected_codec: raise ValueError('Apple 音源实际编码与选择的格式不符')
    dims = E.alac_dims(tracks[0].decoder_params) if selected_codec=='alac' else None
    if selected_codec=='alac' and (not dims or dims['channels']!=2): raise ValueError('Apple 音源不是支持的立体声无损音频')
    if abs(duration - info['duration']) > 2: raise ValueError('Apple 同曲音源与原 M4P 时长不符，停止替换')
    non_prefetch = [x for x in keys if x != E.PREFETCH_KEY]
    if len(non_prefetch) != 1: raise ValueError('Apple 音源缺少唯一内容密钥标识')
    return Prepared(raw, non_prefetch[0], dict(stream='Apple catalog '+selected_codec.upper(), kind=selected_codec, complete=True,
        duration=duration, segments=segments, encrypted_bytes=len(raw), acquisition='apple_catalog_reacquire',
        source_type='m4p', source_sha256=file_digest(p), source_catalog_id=info['catalog_id'],
        source_codec=selected_codec,lossless_source=selected_codec=='alac',
        has_prefetch=E.PREFETCH_KEY in keys,selected_source_quality=dims,
        selected_rendition={k:v for k,v in attrs.items() if k!='URI'}))
