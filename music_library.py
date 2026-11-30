"""Read-only Apple Music Windows library inspection; never writes a musicdb.

Format references: jsharkey13/musicdb-to-json (MIT), rinsuki/musicdb2sqlite,
and Gary Vollink's MusicDB format notes. Unknown blocks are not interpreted.
The fixed AES key below belongs to the database file format, not an account.
"""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
import struct
import zlib


def u32(data, offset):
    return struct.unpack_from('<I', data, offset)[0]


def pid(data, offset):
    return data[offset:offset+8][::-1].hex().upper()


def decode_database(path):
    from Crypto.Cipher import AES
    data=Path(path).read_bytes()
    if len(data)<160 or data[:4]!=b'hfma' or u32(data,8)!=len(data):
        raise ValueError('不支持或不完整的 Apple Music 资料库。')
    header=u32(data,4)
    if not 88<=header<=len(data):raise ValueError('无效的资料库头部长度。')
    encrypted=u32(data,84)
    body=data[header:]
    if encrypted>len(data):encrypted=len(body)//16*16
    if encrypted>len(body) or encrypted%16:raise ValueError('无效的资料库加密区长度。')
    plain=AES.new(b'BHUILuilfghuila3',AES.MODE_ECB).decrypt(body[:encrypted])+body[encrypted:]
    reader=zlib.decompressobj()
    raw=reader.decompress(plain,128*1024*1024)
    if not reader.eof or reader.unconsumed_tail:raise ValueError('资料库解压失败或超过 128 MiB。')
    return data[:header],raw


def chunk(data, offset):
    if offset+12>len(data):raise ValueError('资料库区块头被截断。')
    tag=data[offset:offset+4]
    length=u32(data,offset+(8 if tag==b'boma' else 4))
    if length<12 or offset+length>len(data):raise ValueError('资料库区块长度无效。')
    return tag,data[offset:offset+length],offset+length


STRINGS={2:'title',3:'album',4:'artist',5:'genre',6:'kind',11:'url',12:'composer',
         27:'album_artist',30:'sort_title',31:'sort_album',32:'sort_artist',
         33:'sort_album_artist',34:'sort_composer',43:'isrc',46:'copyright',67:'filepath',200:'name'}


def text_block(block):
    if len(block)<36:return None
    encoding=u32(block,20);size=u32(block,24)
    if encoding not in (1,2) or size!=len(block)-36:raise ValueError('资料库文本区块格式未知。')
    return block[36:].decode('utf-16-le' if encoding==1 else 'utf-8')


@dataclass
class Record:
    offset:int
    end:int
    header:bytes
    blocks:list
    data:dict


def records(path):
    """Return structural records, with track/playlist persistent IDs and known metadata.

    No arbitrary byte search: counts and child boundaries must agree. Later unknown
    format sections are left uninterpreted; track and playlist counts must be complete.
    """
    header,raw=decode_database(path)
    pos=0;tracks=[];playlists=[];expected_tracks=None;expected_playlists=None
    while pos<len(raw):
        if (expected_tracks is not None and len(tracks)==expected_tracks
                and expected_playlists is not None and len(playlists)==expected_playlists):
            break
        tag,block,end=chunk(raw,pos)
        if tag==b'ltma':expected_tracks=u32(block,8)
        elif tag==b'lPma':expected_playlists=u32(block,8)
        elif tag in (b'itma',b'lpma'):
            start=pos;count=u32(block,12);children=[];cursor=end
            data={'id':pid(block,16 if tag==b'itma' else 30)}
            if tag==b'itma':
                data.update(track=struct.unpack_from('<H',block,160)[0],
                            disc=struct.unpack_from('<H',block,84)[0],year=u32(block,168),
                            favorite=block[62]==2)
            else:data['tracks']=[]
            for _ in range(count):
                ctag,child,cursor=chunk(raw,cursor)
                if ctag!=b'boma':raise ValueError('资料库子区块类型不符。')
                subtype=u32(child,12);children.append((subtype,child))
                if subtype in STRINGS and STRINGS[subtype] not in data:
                    data[STRINGS[subtype]]=text_block(child)
                elif tag==b'itma' and subtype==1:
                    if 'duration_ms' not in data:
                        data.update(duration_ms=u32(child,176),size=u32(child,316),date_added=u32(child,112))
                elif tag==b'itma' and subtype==23:
                    data['play_count']=u32(child,32)+u32(child,36)
                elif tag==b'lpma' and subtype==206:
                    if child[20:24]!=b'ipfa':raise ValueError('未知的歌单引用格式。')
                    data['tracks'].append(pid(child,40))
            if cursor-start!=u32(block,8):raise ValueError('资料库记录总长度不符。')
            (tracks if tag==b'itma' else playlists).append(Record(start,cursor,block,children,data))
            pos=cursor;continue
        pos=end
    if expected_tracks is None or len(tracks)!=expected_tracks:
        raise ValueError('曲目记录解析不完整。')
    if expected_playlists is None or len(playlists)!=expected_playlists:
        raise ValueError('歌单记录解析不完整。')
    return dict(header=header,raw=raw,tracks=tracks,playlists=playlists)


def audit(path, plan):
    library=records(path)
    by_path={str(Path(t.data['filepath']).resolve()).casefold():t.data for t in library['tracks'] if t.data.get('filepath')}
    matched=[]
    for row in plan['tracks']:
        original=by_path.get(str(Path(row['encrypted']).resolve()).casefold())
        if original:matched.append(dict(track_id=row['track_id'], original=original,audio=row['audio']))
    return dict(tracks=len(library['tracks']),playlists=len(library['playlists']),
                matched=matched,unmatched=len(plan['tracks'])-len(matched),read_only=True)
