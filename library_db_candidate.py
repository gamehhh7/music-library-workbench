"""Offline candidate builder. No live database or audio is modified by this module."""
from pathlib import Path
import struct
import zlib
from Crypto.Cipher import AES
import music_library as M


def parent_section(raw,start,end):
    cursor=0;found=None
    while cursor<start:
        tag,block,next_cursor=M.chunk(raw,cursor)
        if tag==b'hsma' and cursor<=start<end<=cursor+M.u32(block,8):found=cursor
        cursor=next_cursor
    if found is None:raise ValueError('未找到完整的资料库父区块。')
    return found


def encode(header,raw):
    compressed=zlib.compress(raw)
    header=bytearray(header)
    encrypted=min(M.u32(header,84),len(compressed)//16*16)
    struct.pack_into('<I',header,84,encrypted)
    struct.pack_into('<I',header,8,len(header)+len(compressed))
    return bytes(header)+AES.new(b'BHUILuilfghuila3',AES.MODE_ECB).encrypt(compressed[:encrypted])+compressed[encrypted:]


def remove_test_import(database, candidate, original_id, test_id):
    """Remove a known test-only record, never deduplicate based on titles alone.

    Only an unplayed, unfavorited twin referenced by automatic system playlists
    is eligible. Every other track byte and every surviving playlist reference
    must remain identical after encoding and reparsing the candidate.
    """
    library=M.records(database);raw=bytearray(library['raw'])
    by_id={t.data['id']:t for t in library['tracks']}
    keep,drop=by_id[original_id],by_id[test_id]
    for field in ('title','artist','album','track','disc'):
        if keep.data.get(field)!=drop.data.get(field):raise ValueError('两条记录并非同一曲目，拒绝处理。')
    if drop.data.get('favorite') or drop.data.get('play_count') or not keep.data.get('favorite'):
        raise ValueError('测试条目已有收藏或播放记录，拒绝自动处理。')
    replacements=[(drop.offset,drop.end,b'')];deltas={}
    parent=parent_section(raw,drop.offset,drop.end)
    deltas[parent]=drop.offset-drop.end
    # Track master count is in the first ltma header inside this verified section.
    master=parent+M.u32(raw,parent+4)
    if raw[master:master+4]!=b'ltma' or M.u32(raw,master+8)!=len(library['tracks']):
        raise ValueError('曲目总数或主区块不符。')
    struct.pack_into('<I',raw,master+8,len(library['tracks'])-1)
    references=0
    for playlist in library['playlists']:
        removed=[b for k,b in playlist.blocks if k==206 and M.pid(b,40)==test_id]
        if not removed:continue
        h_bytes=playlist.header
        is_system=(len(h_bytes)==368 and ((h_bytes[44]==1 and h_bytes[79]==0) or h_bytes[79] in (4,65)))
        if not is_system:
            raise ValueError('测试条目已被加入用户歌单，拒绝自动处理。')
        header=bytearray(playlist.header);size=sum(map(len,removed));count=len(removed)
        for offset,amount in ((8,size),(12,count),(16,count)):
            struct.pack_into('<I',header,offset,M.u32(header,offset)-amount)
        block=bytes(header)+b''.join(b for k,b in playlist.blocks if not(k==206 and M.pid(b,40)==test_id))
        replacements.append((playlist.offset,playlist.end,block))
        parent=parent_section(raw,playlist.offset,playlist.end)
        deltas[parent]=deltas.get(parent,0)-size
        references+=count
    for offset,delta in deltas.items():struct.pack_into('<I',raw,offset+8,M.u32(raw,offset+8)+delta)
    for start,end,replacement in sorted(replacements,reverse=True):raw[start:end]=replacement
    with Path(candidate).open('xb') as f:f.write(encode(library['header'],raw))
    verified=M.records(candidate)
    survivors=[t for t in library['tracks'] if t.data['id']!=test_id]
    if len(verified['tracks'])!=len(survivors):raise ValueError('去重后的曲目总数不符。')
    for a,b in zip(survivors,verified['tracks']):
        if a.header!=b.header or a.blocks!=b.blocks:raise ValueError('其他曲目记录发生变化，拒绝候选。')
    for a,b in zip(library['playlists'],verified['playlists']):
        expected=dict(a.data,tracks=[i for i in a.data['tracks'] if i!=test_id])
        if expected!=b.data:raise ValueError('歌单引用发生非预期变化，拒绝候选。')
    return dict(removed_id=test_id,kept_id=original_id,tracks=len(verified['tracks']),
                removed_system_references=references,all_surviving_track_bytes_identical=True,
                user_playlist_references_unchanged=True,media_files_touched=False)
