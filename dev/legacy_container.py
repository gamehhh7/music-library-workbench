"""Historical container reader/writer for developer comparison scripts."""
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

CONTAINER_BOXES = {
    b'moov', b'trak', b'mdia', b'minf', b'stbl', b'udta', b'edts', b'dinf',
    b'mvex', b'moof', b'traf', b'mfra', b'stsd', b'sinf', b'schi', b'wave',
}


@dataclass
class Box:
    type: bytes
    start: int          # 盒起始（含 size/type 头）
    size: int           # 盒总长度
    header: int         # 头长度（8 或 16）
    children: list['Box'] = field(default_factory=list)

    @property
    def body_start(self) -> int:
        return self.start + self.header

    @property
    def body_end(self) -> int:
        return self.start + self.size

    def find(self, typ: bytes) -> Optional['Box']:
        for c in self.children:
            if c.type == typ:
                return c
        return None

    def find_all(self, typ: bytes) -> list['Box']:
        return [c for c in self.children if c.type == typ]

    def path(self, *types: bytes) -> Optional['Box']:
        cur: Optional[Box] = self
        for t in types:
            if cur is None:
                return None
            cur = cur.find(t)
        return cur


def iter_boxes(buf: bytes, start: int, end: int, depth: int = 0,
               max_depth: int = 12, want_children: bool = True) -> Iterator[Box]:
    off = start
    while off + 8 <= end:
        size = struct.unpack_from('>I', buf, off)[0]
        typ = buf[off + 4:off + 8]
        hdr = 8
        if size == 1:
            if off + 16 > end:
                return
            size = struct.unpack_from('>Q', buf, off + 8)[0]
            hdr = 16
        elif size == 0:
            size = end - off
        if size < hdr or off + size > end:
            return
        box = Box(typ, off, size, hdr)
        if want_children and typ in CONTAINER_BOXES and depth < max_depth:
            inner = off + hdr + (4 if typ == b'meta' else 0)
            box.children = list(iter_boxes(buf, inner, off + size, depth + 1, max_depth))
        yield box
        off += size


def parse_boxes(buf: bytes, start: int = 0, end: Optional[int] = None) -> list[Box]:
    return list(iter_boxes(buf, start, end if end is not None else len(buf)))


def make_box(typ: bytes, payload: bytes) -> bytes:
    return struct.pack('>I', len(payload) + 8) + typ + payload


def full_box(typ: bytes, version: int, flags: int, payload: bytes) -> bytes:
    return make_box(typ, struct.pack('>B', version) + flags.to_bytes(3, 'big') + payload)


def box_payload(buf: bytes, box: Box) -> bytes:
    return buf[box.body_start:box.body_end]


# =============================================================================
@dataclass
class InitInfo:
    timescale: int
    frame_length: int
    bit_depth: int
    channels: int
    sample_rate: int
    avg_bitrate: int
    max_frame_bytes: int
    codec: str                  # 原始编码，如 alac
    scheme: str                 # 加密方案，如 cbcs / cenc
    scheme_version: int
    is_protected: int
    per_sample_iv_size: int
    crypt_byte_block: int
    skip_byte_block: int
    default_kid: bytes
    constant_iv: Optional[bytes]
    alac_cookie: Optional[bytes]
    raw: bytes


def parse_init(buf: bytes) -> InitInfo:
    boxes = parse_boxes(buf)
    moov = next(b for b in boxes if b.type == b'moov')
    mdhd = moov.path(b'trak', b'mdia', b'mdhd')
    timescale = struct.unpack_from('>I', buf, mdhd.body_start + 4 + 8)[0] if mdhd else 0
    stsd = moov.path(b'trak', b'mdia', b'minf', b'stbl', b'stsd')
    if stsd is None:
        raise RuntimeError('init 里找不到 stsd')
    # stsd: version/flags(4) + entry_count(4) + entries
    esize, etype = struct.unpack_from('>I4s', buf, stsd.body_start + 8)
    entry_start = stsd.body_start + 8
    entry_end = entry_start + esize
    codec = etype.decode('latin-1')
    # AudioSampleEntry: reserved(6) + data_ref_index(2) + ...
    p = entry_start + 8
    (version, revision, vendor, channels, samplesize,
     compression_id, packet_size, samplerate_fixed) = struct.unpack_from('>HHIHHHHI', buf, p)
    sample_rate = samplerate_fixed >> 16
    child_start = p + 20
    # version 1/2 有额外字段
    if version == 1:
        child_start += 16
    elif version == 2:
        child_start += 36
    kids = list(iter_boxes(buf, child_start, entry_end, max_depth=6))
    alac_cookie = None
    for k in kids:
        if k.type == b'alac':
            alac_cookie = buf[k.start:k.body_end]
    frma = schm = tenc = None
    for k in kids:
        if k.type == b'sinf':
            frma = k.find(b'frma')
            schm = k.find(b'schm')
            schi = k.find(b'schi')
            if schi is not None:
                tenc = schi.find(b'tenc')
    real_codec = buf[frma.body_start:frma.body_end].decode('latin-1') if frma else codec
    if schm:
        scheme = buf[schm.body_start:schm.body_start + 4].decode('latin-1')
        scheme_ver = struct.unpack_from('>I', buf, schm.body_start + 4)[0]
    else:
        scheme, scheme_ver = '', 0

    # ALAC magic cookie
    frame_length = bit_depth = ch = sr = avg_br = max_fb = 0
    if alac_cookie:
        c = alac_cookie  # size(4)+'alac'(4)+ver/flags(4)+config
        (frame_length, compat, bit_depth, pb, mb, kb, ch,
         max_run) = struct.unpack_from('>IBBBBBBH', c, 12)
        max_fb, avg_br, sr = struct.unpack_from('>III', c, 12 + 12)

    is_prot = iv_size = crypt_bb = skip_bb = 0
    kid = b'\x00' * 16
    const_iv = None
    if tenc:
        b = tenc.body_start
        ver = buf[b]
        q = b + 4
        if ver == 1:
            crypt_bb = buf[q + 1] >> 4
            skip_bb = buf[q + 1] & 0xF
            q += 2
        is_prot = buf[q]
        iv_size = buf[q + 1]
        q += 2
        kid = buf[q:q + 16]
        q += 16
        if iv_size == 0:
            const_iv = buf[q:q + 16]
    return InitInfo(
        timescale=timescale or sample_rate, frame_length=frame_length,
        bit_depth=bit_depth, channels=ch, sample_rate=sr or sample_rate,
        avg_bitrate=avg_br, max_frame_bytes=max_fb,
        codec=real_codec, scheme=scheme, scheme_version=scheme_ver,
        is_protected=is_prot, per_sample_iv_size=iv_size,
        crypt_byte_block=crypt_bb, skip_byte_block=skip_bb,
        default_kid=kid, constant_iv=const_iv, alac_cookie=alac_cookie, raw=buf,
    )


# =============================================================================
# 4. 分片解析：抽取加密样本
# =============================================================================

@dataclass
class Sample:
    index: int          # 全局样本序号
    frag: int           # 所属分片序号
    offset: int         # 在文件中的绝对偏移
    size: int
    duration: int
    iv: Optional[bytes]


def iter_fragments(buf: bytes) -> Iterator[tuple[Box, list[Box]]]:
    """产出 (moof, [mdat...])，按文件顺序。"""
    for box in iter_boxes(buf, 0, len(buf), want_children=False):
        if box.type != b'moof':
            continue
        moof = box
        children = list(iter_boxes(buf, moof.body_start, moof.body_end))
        moof.children = children
        # 紧随其后的 mdat
        mdat_off = moof.start + moof.size
        mdats = []
        if mdat_off + 8 <= len(buf):
            msize, mtype = struct.unpack_from('>I4s', buf, mdat_off)
            if mtype == b'mdat':
                mdats.append(Box(mtype, mdat_off, msize, 8))
        yield moof, mdats


def parse_fragment(buf: bytes, moof: Box, first_index: int) -> tuple[list[Sample], int]:
    """从 moof 里解析出样本列表。返回 (samples, next_index)。"""
    samples: list[Sample] = []
    for traf in moof.find_all(b'traf'):
        tfhd = traf.find(b'tfhd')
        if tfhd is None:
            continue
        flags = struct.unpack_from('>I', buf, tfhd.body_start)[0] & 0xFFFFFF
        q = tfhd.body_start + 4
        q += 4  # track_ID
        base = moof.start
        if flags & 0x1:                       # base-data-offset-present
            base = struct.unpack_from('>Q', buf, q)[0]
            q += 8
        if flags & 0x2:                       # sample-description-index-present
            q += 4
        default_dur = 0
        if flags & 0x8:
            default_dur = struct.unpack_from('>I', buf, q)[0]
            q += 4
        default_size = 0
        if flags & 0x10:
            default_size = struct.unpack_from('>I', buf, q)[0]
            q += 4
        # 0x020000 default-base-is-moof -> base = moof.start（默认即如此）

        # senc: 每样本 IV
        ivs: list[Optional[bytes]] = []
        senc = traf.find(b'senc')
        if senc is not None:
            b = senc.body_start
            ver = buf[b]
            sflags = int.from_bytes(buf[b + 1:b + 4], 'big')
            p = b + 4
            count = struct.unpack_from('>I', buf, p)[0]
            p += 4
            if ver == 0:
                ivsize = 8 if (sflags & 0x2) else 0
                avail = senc.body_end - p
                if count and avail >= count * 16:
                    ivsize = 16
                elif count and avail >= count * 8:
                    ivsize = 8
                for _ in range(count):
                    ivs.append(buf[p:p + ivsize] if ivsize else None)
                    p += ivsize
            else:
                # subsample 形式：不做支持，交给 temari（它只用整样本）
                ivs = [None] * count

        for trun in traf.find_all(b'trun'):
            tflags = struct.unpack_from('>I', buf, trun.body_start)[0] & 0xFFFFFF
            p = trun.body_start + 4
            count = struct.unpack_from('>I', buf, p)[0]
            p += 4
            data_off = 0
            if tflags & 0x1:
                data_off = struct.unpack_from('>i', buf, p)[0]
                p += 4
            if tflags & 0x4:
                p += 4  # first-sample-flags
            curs = base + data_off
            for i in range(count):
                dur = default_dur
                size = default_size
                if tflags & 0x100:
                    dur = struct.unpack_from('>I', buf, p)[0]
                    p += 4
                if tflags & 0x200:
                    size = struct.unpack_from('>I', buf, p)[0]
                    p += 4
                if tflags & 0x400:
                    p += 4
                if tflags & 0x800:
                    p += 4
                iv = ivs[first_index + len(samples)] if (first_index + len(samples)) < len(ivs) else None
                samples.append(Sample(index=first_index + len(samples),
                                      frag=0, offset=curs, size=size,
                                      duration=dur, iv=iv))
                curs += size
    return samples, first_index + len(samples)


def extract_samples(buf: bytes) -> tuple[list[Sample], int]:
    """遍历所有分片，得到全部样本（含 frac 序号）。"""
    all_samples: list[Sample] = []
    idx = 0
    for fi, (moof, _mdat) in enumerate(iter_fragments(buf)):
        ss, idx = parse_fragment(buf, moof, idx)
        for s in ss:
            s.frag = fi
        all_samples.extend(ss)
    return all_samples, idx


# =============================================================================
def build_m4a(init: InitInfo, samples: list[Sample],
              decrypted: list[bytes], brand: bytes = b'M4A ') -> bytes:
    """用解密后的样本自建一个标准 progressive MP4。"""
    sr = init.sample_rate
    ts = init.timescale or sr
    ch = init.channels
    total_dur_ts = sum(s.duration for s in samples) * ts // sr if sr else 0

    # ---- stsd: alac sample entry ----
    cookie = init.alac_cookie
    if cookie is None:
        raise RuntimeError('没有 ALAC magic cookie，无法构建 alac sample entry')
    aase = struct.pack('>6sH', b'\x00' * 6, 1)          # reserved + data_ref_index
    aase += struct.pack('>HHIHHHHI', 0, 0, 0, ch, init.bit_depth, 0, 0, sr << 16)
    alac_entry = make_box(b'alac', aase + cookie)
    stsd = full_box(b'stsd', 0, 0, struct.pack('>I', 1) + alac_entry)

    # ---- stts / stsz / stsc / stco ----
    # 相邻样本时长相同则合并
    stts_entries = []
    for s in samples:
        if stts_entries and stts_entries[-1][1] == s.duration:
            stts_entries[-1][0] += 1
        else:
            stts_entries.append([1, s.duration])
    stts = full_box(b'stts', 0, 0,
                    struct.pack('>I', len(stts_entries))
                    + b''.join(struct.pack('>II', c, d) for c, d in stts_entries))
    sizes = [len(d) for d in decrypted]
    stsz = full_box(b'stsz', 0, 0, struct.pack('>II', 0, len(sizes))
                    + b''.join(struct.pack('>I', x) for x in sizes))
    # 一个 chunk = 一个样本，最简单且永远正确
    stsc = full_box(b'stsc', 0, 0, struct.pack('>I', 1) + struct.pack('>III', 1, 1, 1))
    # stco 稍后填（mdat 偏移依赖头部长度）

    def build_stbl(mdat_data_offset: int) -> bytes:
        # 每个样本一个 chunk，chunk offset 逐样本累加
        offs = []
        cur = mdat_data_offset
        for d in decrypted:
            offs.append(cur)
            cur += len(d)
        stco = full_box(b'stco', 0, 0, struct.pack('>I', len(offs))
                        + b''.join(struct.pack('>I', o) for o in offs))
        return make_box(b'stbl', stsd + stts + stsc + stsz + stco)

    def build_moov(stbl: bytes) -> bytes:
        matrix = struct.pack('>9i', 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
        mvhd = full_box(b'mvhd', 0, 0,
                        struct.pack('>IIIIihh', 0, 0, ts, total_dur_ts, 0x10000, 0x100, 0)
                        + b'\x00' * 8 + matrix + b'\x00' * 24 + struct.pack('>I', 2))
        tkhd = full_box(b'tkhd', 0, 1,
                        struct.pack('>IIIII', 0, 0, 1, 0, total_dur_ts)
                        + b'\x00' * 8 + struct.pack('>HHHH', 0, 0, 0, 0)
                        + matrix + struct.pack('>II', 0, 0))
        mdhd = full_box(b'mdhd', 0, 0,
                        struct.pack('>IIIIHH', 0, 0, ts, total_dur_ts, 0x55C4, 0))
        hdlr = full_box(b'hdlr', 0, 0,
                        struct.pack('>I', 0) + b'soun' + b'\x00' * 12 + b'SoundHandler\x00')
        smhd = full_box(b'smhd', 0, 0, struct.pack('>HH', 0, 0))
        url_ = full_box(b'url ', 0, 1, b'')
        dref = full_box(b'dref', 0, 0, struct.pack('>I', 1) + url_)
        dinf = make_box(b'dinf', dref)
        minf = make_box(b'minf', smhd + dinf + stbl)
        mdia = make_box(b'mdia', mdhd + hdlr + minf)
        trak = make_box(b'trak', tkhd + mdia)
        return make_box(b'moov', mvhd + trak)

    ftyp = make_box(b'ftyp', brand + struct.pack('>I', 0) + b'M4A ' + b'isom' + b'mp42')
    # 两遍：先估算 moov 长度以确定 mdat 数据偏移
    mdat_hdr = 8
    guess = len(ftyp) + 4096 + mdat_hdr
    moov = build_moov(build_stbl(guess))
    for _ in range(4):
        new_guess = len(ftyp) + len(moov) + mdat_hdr
        if new_guess == guess:
            break
        guess = new_guess
        moov = build_moov(build_stbl(guess))
    payload = b''.join(decrypted)
    return ftyp + moov + make_box(b'mdat', payload)
