"""Read one existing wrapper session value without copying its disk image.

QEMU holds the ext4 image open; archive programs cannot always share that handle.
This deliberately small, read-only reader accepts only the root MUSIC_TOKEN file.
It does not mount, repair, write or enumerate unrelated account files.
"""
import struct
from pathlib import Path


def read_music_token(image):
    with Path(image).open('rb') as disk:
        size = disk.seek(0, 2)

        def read(offset, length):
            if offset < 0 or length < 0 or offset + length > size:
                raise ValueError('登录缓存文件系统越界')
            disk.seek(offset)
            value = disk.read(length)
            if len(value) != length:
                raise ValueError('登录缓存读取不完整')
            return value

        sb = read(1024, 1024)
        u16 = lambda data, off: struct.unpack_from('<H', data, off)[0]
        u32 = lambda data, off: struct.unpack_from('<I', data, off)[0]
        if u16(sb, 56) != 0xef53 or u32(sb, 24) > 6:
            raise ValueError('不支持的登录缓存文件系统')
        block_size = 1024 << u32(sb, 24)
        per_group, inode_size = u32(sb, 40), u16(sb, 88)
        desc_size = max(32, u16(sb, 254)) if u32(sb, 96) & 0x80 else 32
        if not per_group or not 128 <= inode_size <= block_size or desc_size > block_size:
            raise ValueError('登录缓存文件系统参数异常')

        def inode(number):
            if not 1 <= number <= u32(sb, 0):
                raise ValueError('登录缓存 inode 越界')
            group, index = divmod(number - 1, per_group)
            desc = read((u32(sb, 20) + 1) * block_size + group * desc_size, desc_size)
            table = u32(desc, 8) + (u32(desc, 40) << 32 if desc_size >= 64 else 0)
            return read(table * block_size + index * inode_size, inode_size)

        def extents(node, expected_depth=None):
            magic, count, maximum, depth = struct.unpack_from('<HHHH', node)
            if (magic != 0xf30a or count > maximum or 12 + count * 12 > len(node)
                    or depth > 3 or expected_depth is not None and depth != expected_depth):
                raise ValueError('登录缓存 extent 异常')
            result = []
            for off in range(12, 12 + count * 12, 12):
                logical = u32(node, off)
                if depth:
                    child = u32(node, off + 4) + (u16(node, off + 8) << 32)
                    result.extend(extents(read(child * block_size, block_size), depth - 1))
                else:
                    length = u16(node, off + 4)
                    if not length or length > 32768:
                        raise ValueError('登录缓存包含未初始化 extent')
                    physical = u32(node, off + 8) + (u16(node, off + 6) << 32)
                    result.append((logical, physical, length))
            return result

        def contents(node, limit):
            length = u32(node, 4) + (u32(node, 108) << 32)
            if not 0 < length <= limit:
                raise ValueError('登录缓存内容大小异常')
            if u32(node, 32) & 0x80000:
                runs = extents(node[40:100])
            else:
                # Old ext2 direct blocks suffice for the small root token file.
                if length > 12 * block_size:
                    raise ValueError('不支持的登录缓存块布局')
                runs = [(i, u32(node, 40 + i * 4), 1)
                        for i in range((length + block_size - 1) // block_size)]
            data = bytearray(length)
            covered = 0
            for logical, physical, blocks in sorted(runs):
                start = logical * block_size
                take = min(blocks * block_size, length - start)
                if take <= 0:
                    continue
                if not physical or start != covered:
                    raise ValueError('登录缓存包含空洞或重叠数据')
                data[start:start + take] = read(physical * block_size, take)
                covered += take
            if covered != length:
                raise ValueError('登录缓存数据不完整')
            return bytes(data)

        root = inode(2)
        if u16(root, 0) & 0xf000 != 0x4000:
            raise ValueError('登录缓存根目录异常')
        directory = contents(root, 1024 * 1024)
        off = 0
        matches = []
        while off + 8 <= len(directory):
            number, rec_len, name_len = struct.unpack_from('<IHB', directory, off)
            if rec_len < 8 or rec_len % 4 or off + rec_len > len(directory) or name_len > rec_len - 8:
                raise ValueError('登录缓存目录记录异常')
            if number and directory[off + 8:off + 8 + name_len] == b'MUSIC_TOKEN':
                matches.append(number)
            off += rec_len
        if len(matches) != 1:
            raise ValueError('解密服务尚未保存唯一登录状态')
        value = inode(matches[0])
        if u16(value, 0) & 0xf000 != 0x8000:
            raise ValueError('登录缓存必须是普通文件')
        first = contents(value, 65536)
        # Do not consume a value concurrently changed by a login operation.
        if first != contents(inode(matches[0]), 65536):
            raise ValueError('登录状态正在更新，请稍后重试')
        return first
