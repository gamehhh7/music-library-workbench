"""MOVPKG discovery, stream assembly, media adapters and local metadata."""
from __future__ import annotations

import base64
import json
import os
import re
import struct
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, Optional

@dataclass
class Segment:
    seq: int
    path: str
    length: int
    offset: int
    duration: float
    time: float


@dataclass
class StreamInfo:
    stream_id: str
    network_url: str
    local_playlist: Optional[str]
    complete: bool
    peak_bandwidth: int
    unique_id: Optional[str]
    init_path: Optional[str]
    init_len: int
    init_url: Optional[str]
    segments: list[Segment]
    media_type: Optional[str] = None
    directory: Optional[str] = None

    @property
    def kind(self) -> str:
        u = (self.network_url or '').lower()
        if 'alac' in u:
            return 'alac'
        if 'ec3' in u or 'atmos' in u:
            return 'atmos'
        if 'mp4a' in u or 'aac' in u:
            return 'aac'
        return 'unknown'


def _txt(el, tag):
    """按本地名查找子元素并取文本（自动忽略 XML 命名空间）。"""
    if el is None:
        return None
    for c in el:
        if _strip_ns(c.tag) == tag:
            return c.text
    return None


def _child(el, tag):
    if el is None:
        return None
    for c in el:
        if _strip_ns(c.tag) == tag:
            return c
    return None


def _children(el, tag):
    if el is None:
        return []
    return [c for c in el if _strip_ns(c.tag) == tag]


def _strip_ns(tag: str) -> str:
    return tag.split('}', 1)[1] if '}' in tag else tag


def read_stream_info(pkg: Path, stream_id: str, path: str) -> StreamInfo:
    """解析某个 Stream 的 StreamInfoBoot.xml —— 权威的分段索引。"""
    folder=(pkg/path).resolve()
    if not folder.is_relative_to(pkg.resolve()):raise ValueError('流目录超出源包。')
    fp=folder/'StreamInfoBoot.xml'
    root = ET.parse(fp).getroot()
    mp = _child(root, 'MediaPlaylist')
    network_url = _txt(mp, 'NetworkURL') or ''
    local_pl = _txt(mp, 'PathToLocalCopy')
    isegs = _child(root, 'MediaInitializationSegments')
    init_path = init_len = init_url = None
    i = _child(isegs, 'ISEG') if isegs is not None else None
    if i is not None:
        init_path = i.get('PATH')
        init_len = int(i.get('Len', '0'))
        init_url = i.get('URL')
    segs: list[Segment] = []
    for s in _children(_child(root, 'MediaSegments'), 'SEG'):
        segs.append(Segment(
            seq=int(s.get('SeqNum', '0')),
            path=s.get('PATH', ''),
            length=int(s.get('Len', '0')),
            offset=int(s.get('Off', '0')),
            duration=float(s.get('Dur', '0')),
            time=float(s.get('Tim', '0')),
        ))
    names=[seg.path for seg in segs]+([init_path] if init_path else [])
    if any(not name or not (folder/name).resolve().is_relative_to(folder) for name in names):raise ValueError('分片位置与流目录不符。')
    if len({seg.seq for seg in segs})!=len(segs):raise ValueError('源包含重复的分段序号。')
    segs.sort(key=lambda x: x.seq)
    mtl = _children(_child(root, 'MediaTypeList'), 'MediaType')
    media_type = mtl[0].get('type') if mtl else None
    return StreamInfo(
        stream_id=stream_id, network_url=network_url or '',
        local_playlist=local_pl,
        complete=(_txt(root, 'Complete') or 'NO').upper() == 'YES',
        peak_bandwidth=int(_txt(root, 'PeakBandwidth') or 0),
        unique_id=_txt(root, 'UniqueIdentifier'),
        init_path=init_path, init_len=init_len, init_url=init_url,
        segments=segs, media_type=media_type, directory=path,
    )


@dataclass
class Package:
    root: Path
    streams: list[StreamInfo]

    def audio_stream(self, prefer: str = 'alac') -> StreamInfo:
        """挑选音轨流：优先能完整还原、且编码符合预期的。"""
        have = [s for s in self.streams if s.init_path and s.segments]
        if not have:
            # 退一步：有本地 m3u8 但没有 segment 索引的流
            have = [s for s in self.streams if s.local_playlist]
        if not have:
            raise RuntimeError('包里找不到任何可用的流（无 init/segment/playlist）')
        pref = [s for s in have if s.kind == prefer]
        pool = pref or have
        pool.sort(key=lambda s: (not s.complete, -s.peak_bandwidth))
        return pool[0]


def open_package(pkg_dir: str | Path) -> Package:
    pkg = Path(pkg_dir)
    if pkg.is_file():
        if pkg.suffix.lower() == '.movpkg':
            raise ValueError('此单文件 .movpkg 的封装尚未验证，不能当作同级目录包读取。请提供包含 boot.xml 的完整目录包。')
        pkg = pkg.parent
    boot = pkg / 'boot.xml'
    if not boot.exists():
        # 允许直接传入包含 boot.xml 的目录
        cands = list(pkg.glob('*/boot.xml'))
        if not cands:
            raise FileNotFoundError(f'{pkg} 下没有 boot.xml，不是 .movpkg 包')
        if len(cands)!=1:raise ValueError('源中有多个 boot.xml，无法唯一选择。')
        boot = cands[0]
        pkg = boot.parent
    root = ET.parse(boot).getroot()
    streams = []
    for st in root.iter():
        if _strip_ns(st.tag) != 'Stream':
            continue
        sid = st.get('ID')
        path = st.get('Path') or sid
        streams.append(read_stream_info(pkg, sid, path))
    return Package(root=pkg, streams=streams)


def assemble_encrypted(pkg: Package, stream: StreamInfo) -> bytes:
    """把分段的字节区间按序号拼回完整的加密 fMP4。"""
    out=bytearray()
    folder=pkg.root/(stream.directory or stream.stream_id)
    parts=([(stream.init_path,stream.init_len)] if stream.init_path else [])+[(seg.path,seg.length) for seg in stream.segments]
    from net_state import poll
    for name,expected in parts:
        poll()
        with (folder/name).open('rb') as f:
            previous=len(out)
            while chunk:=f.read(1024*1024):
                poll()
                out.extend(chunk)
            if expected and len(out)-previous!=expected:raise ValueError('分片长度与索引不符：'+name)
    return bytes(out)


class TemariDecryptor:
    def __init__(self, template_json: str):
        import temari
        self._temari = temari
        self.handle = temari.Temari.from_json(template_json)

    def decrypt_many(self, samples: list[bytes]) -> list[bytes]:
        return self.handle.decrypt_par(samples)

    def close(self):
        try:
            self.handle.close()
        except Exception:
            pass


class RawKeyDecryptor:
    """已知内容密钥时的纯 Python 解密（cbcs / cenc，AES-CBC / AES-CTR）。"""

    def __init__(self, key: bytes, scheme: str = 'cbcs',
                 crypt_bb: int = 0, skip_bb: int = 0, constant_iv: Optional[bytes] = None):
        from Crypto.Cipher import AES
        self._AES = AES
        self.key = key
        self.scheme = (scheme or 'cbcs').lower()
        # tenc 里 crypt=0/skip=0 表示"整样本加密"（无模式跳过）
        self.full_sample = (crypt_bb == 0 and skip_bb == 0)
        self.crypt_bb = crypt_bb if crypt_bb else (1 << 30)
        self.skip_bb = skip_bb or 0
        self.constant_iv = constant_iv

    def decrypt_sample(self, data: bytes, iv: Optional[bytes]) -> bytes:
        AES = self._AES
        use_iv = iv or self.constant_iv or b'\x00' * 16
        if len(use_iv) == 8:
            use_iv = b'\x00' * 8 + use_iv
        out = bytearray(data)
        bs = 16
        if self.scheme == 'cenc':
            ctr = AES.new(self.key, AES.MODE_CTR,
                          nonce=b'', initial_value=int.from_bytes(use_iv[:16], 'big'))
            return ctr.decrypt(data)
        # cbcs：按 (crypt_bb : skip_bb) 个 16 字节块作模式解密，CBC 链贯穿整样本
        nblocks = len(out) // bs
        prev = use_iv[:16]
        blk = 0
        while blk < nblocks:
            n = self.crypt_bb
            if blk + n > nblocks:
                n = nblocks - blk
            if n > 0:
                chunk = AES.new(self.key, AES.MODE_CBC, prev).decrypt(bytes(out[blk * bs:(blk + n) * bs]))
                out[blk * bs:(blk + n) * bs] = chunk
                prev = bytes(data[(blk + n - 1) * bs:(blk + n) * bs])
            blk += n + self.skip_bb
        return bytes(out)

    def decrypt_many(self, samples: list[bytes], ivs: list[Optional[bytes]]) -> list[bytes]:
        return [self.decrypt_sample(s, iv) for s, iv in zip(samples, ivs)]

    def encrypt_sample(self, data: bytes, iv: Optional[bytes]) -> bytes:
        """decrypt_sample 的严格逆运算（仅用于自检往返验证）。"""
        AES = self._AES
        use_iv = iv or self.constant_iv or b'\x00' * 16
        if len(use_iv) == 8:
            use_iv = b'\x00' * 8 + use_iv
        out = bytearray(data)
        bs = 16
        if self.scheme == 'cenc':
            ctr = AES.new(self.key, AES.MODE_CTR,
                          nonce=b'', initial_value=int.from_bytes(use_iv[:16], 'big'))
            return ctr.encrypt(data)
        nblocks = len(out) // bs
        prev = use_iv[:16]
        blk = 0
        while blk < nblocks:
            n = self.crypt_bb
            if blk + n > nblocks:
                n = nblocks - blk
            if n > 0:
                chunk = AES.new(self.key, AES.MODE_CBC, prev).encrypt(
                    bytes(out[blk * bs:(blk + n) * bs]))
                out[blk * bs:(blk + n) * bs] = chunk
                prev = chunk[-bs:]        # 用新产生的密文块续链
            blk += n + self.skip_bb
        return bytes(out)

    def close(self):
        pass


def load_wrapper_template(wrapper_url: str, adam_id: str, uri: str) -> str:
    """从 wrapper-lite 取 FairPlay 模板。"""
    import urllib.parse
    from net_state import read_url
    q = urllib.parse.urlencode({'adamId': adam_id, 'uri': uri})
    body = json.loads(read_url(f'{wrapper_url.rstrip("/")}/key?{q}', timeout=30, limit=4 * 1024 * 1024))
    if body.get('code') not in (0, None):
        raise RuntimeError(f'wrapper /key 失败: {body.get("code")} {body.get("msg")}')
    data = body.get('data', body)
    return json.dumps(data) if isinstance(data, dict) else str(data)


# =============================================================================
def guess_metadata(pkg_dir: Path) -> dict:
    """Apple Music 的命名: `<碟>-<轨> <标题>.movpkg`，父目录=专辑，祖父=专辑艺人。

    注意：**单碟专辑 Apple 会省略碟号**，直接写成 `01 标题.movpkg`
    （实测单曲「'S/' The Way / Sophie - Single」就是这种），此时碟号按 1 处理。
    """
    name = pkg_dir.name
    m = re.match(r'^(\d+)-(\d+)\s+(.*?)\.(?:movpkg|m4p)$', name, re.I)
    disc = track = None
    title = pkg_dir.stem if pkg_dir.suffix.casefold() in ('.movpkg','.m4p') else name
    if m:
        disc, track, title = int(m.group(1)), int(m.group(2)), m.group(3)
    else:
        m2 = re.match(r'^(\d+)\s+(.*?)\.(?:movpkg|m4p)$', name, re.I)      # 无碟号：`01 标题`
        if m2:
            disc, track, title = 1, int(m2.group(1)), m2.group(2)
    album = pkg_dir.parent.name if pkg_dir.parent else ''
    artist = pkg_dir.parent.parent.name if pkg_dir.parent and pkg_dir.parent.parent else ''
    cover = None
    for cand in ('cover.jpg', 'Cover.jpg', 'folder.jpg', 'Folder.jpg'):
        p = pkg_dir.parent / cand
        if p.exists():
            cover = p
            break
    result = {'title': title, 'disc': disc, 'track': track,
              'album': album, 'artist': artist, 'cover': cover}
    if pkg_dir.suffix.casefold() == '.m4p':
        from m4p_source import metadata
        result.update(metadata(pkg_dir))
    return result


def __getattr__(name):
    historical={'Box','InitInfo','Sample','iter_boxes','parse_boxes','make_box','full_box','box_payload','parse_init','iter_fragments','parse_fragment','extract_samples','build_m4a','CONTAINER_BOXES'}
    if (name in historical and not getattr(sys,'frozen',False)
            and (Path(__file__).parent / 'dev' / 'legacy_container.py').is_file()):
        from importlib import import_module
        return getattr(import_module('dev.legacy_container'),name)
    raise AttributeError(name)
