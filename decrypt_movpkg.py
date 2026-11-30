"""
decrypt_movpkg —— Apple Music 订阅离线包(.movpkg) -> 无 DRM ALAC 引擎 + CLI

本文件既是命令行工具，也是 GUI(gui.py) 的后端引擎。GUI 只调用下面 `API` 段里的函数。

三层原理
  1. .movpkg 是"字节区间缓存"：StreamInfoBoot.xml 给出 init/分段的 Len/Off/SeqNum，
     它们同属一个远端 fMP4，按 SeqNum 拼接即 100% 还原加密文件（无需联网）。
  2. 加密是 FairPlay SAMPLE-AES / cbcs：enca + sinf(frma=alac, schm=cbcs) + tenc；
     moof/trun 给样本边界，mdat 是密文。
  3. 内容密钥在 Apple 服务器上，必须用账号经 wrapper 换取（或手工提供）。

命令
  probe    分析结构（不联网、不解密）
  testkey  只解前 N 个分片，用 ffmpeg 解码成功与否判定密钥源是否有效
  decrypt  全量解密 + 写元数据/封面 + 校验
  selftest 自检：依赖、加密往返、样本铺设一致性
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, asdict
from pathlib import Path

from project_paths import resource_root, state_root
import export_store as store
from net_state import read_url, read_response, poll, task_scope
from file_state import atomic_json, operation_lock, ensure_separate, package_digest, digest
HERE = resource_root()
if not getattr(sys, 'frozen', False):
    sys.path.insert(0, str(HERE))

from recycle_policy import recycle_path, RecycleDirectory, replace_output

import movpkg_decrypt as MP          # noqa: E402
from src import mp4 as V3MP4         # noqa: E402
from src import defrag as V3DEFRAG   # noqa: E402
from src import alac_fix as V3ALAC   # noqa: E402

DEFAULT_TEMPLATE = HERE / 'vendor' / 'prefetch_template.json'
FFDIR = HERE / 'vendor' / 'ffmpeg' / 'ffmpeg-9.0.2-essentials_build' / 'bin'
FFMPEG = FFDIR / 'ffmpeg.exe'
FFPROBE = FFDIR / 'ffprobe.exe'
PREFETCH_KEY = 'skd://itunes.apple.com/P000000000/s1/e1'
CONFIG_PATH = state_root() / 'movpkg-decrypt.config.json'
CONFIG_LOCK = threading.Lock()


# ===========================================================================
# 配置
# ===========================================================================

# 输出音质档位：'位深/采样率'。'auto' 表示保持源规格（永不转换）。
# 顺序即 UI 下拉框顺序，第 3 项（16bit/48kHz）是默认值。
QUALITY_PRESETS: list[tuple[str, str]] = [
    ('保持源规格（不转换）', 'auto'),
    ('16 bit / 44.1 kHz', '16/44100'),
    ('16 bit / 48 kHz', '16/48000'),
    ('24 bit / 48 kHz', '24/48000'),
    ('24 bit / 96 kHz', '24/96000'),
    ('24 bit / 192 kHz', '24/192000'),
]


def parse_quality(value: str) -> tuple[int, int] | None:
    """把 '16/48000' 解析成 (bits, sample_rate)；'auto'/空/非法 → None。"""
    v = str(value or '').strip().lower()
    if v in ('', 'auto'):
        return None
    m = re.fullmatch(r'(\d+)\s*/\s*(\d+)', v)
    if not m:
        return None
    bits, rate = int(m.group(1)), int(m.group(2))
    if bits not in (16, 24) or rate not in (44100, 48000, 88200, 96000, 176400, 192000):
        return None
    return bits, rate


def quality_score(bits: int, rate: int) -> int:
    """音质比较用的标量：采样率 × 位深。越大越高。"""
    return int(rate) * int(bits)



@dataclass
class Options:
    wrapper: str = 'http://127.0.0.1:12340'
    wrapper_dir: str = ''                  # wrapper-lite-qemu.exe 所在目录（GUI 登录/启停用）
    wrapper_accel: str = ''                # '' = 自动探测（会回退 TCG）；whpx/tcg = 强制
    lyrics: bool = False
    prefer_local_cover: bool = False
    disc_subdirs: bool = False
    filename_format: str = 'source'
    album_map: str = str(state_root() / 'album-map.json')
    force_album_id: bool = False
    album_id: str = ''
    country: str = 'jp'
    auto_album: bool = True
    key_hex: str = ''
    key_uri: str = ''
    adam_id: str = ''
    verify: bool = True
    cover: bool = True
    cover_size: int = 800                  # 封面统一成 N×N（方形裁切）
    skip_existing: bool = False
    frags: int | None = None
    jobs: int = 3                          # TCG 下 /key 每次要 1.7~2.4 秒，并发能把它藏掉
    organize: str = 'album'                # off | album（按专辑名分文件夹）| artist_album
    # 输出音质：**单个档位选择**（位深 + 采样率组合），不设上限而是"阈值"。
    # 规则：源音质 **低于或等于** 所选档位 → 不转换（保持原始无损规格）；
    #       源音质 **高于** 所选档位 → 转成该档位。
    # 比较方式：quality_score = 采样率 × 位深（见 parse_quality / transcode_quality）。
    out_quality: str = '16/48000'          # auto | 16/44100 | 16/48000 | 24/48000 | 24/96000 | 24/192000

    @staticmethod
    def quality_choices() -> list[tuple[str, str]]:
        """给 UI/CLI 用的输出音质档位：[(显示名, 取值), ...]，第一项为默认。"""
        return QUALITY_PRESETS

    @classmethod
    def load(cls) -> 'Options':
        if CONFIG_PATH.exists():
            try:
                d = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
                return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})
            except Exception:
                pass
        return cls()

    def save(self) -> None:
        with CONFIG_LOCK, operation_lock(CONFIG_PATH):
            atomic_json(CONFIG_PATH, asdict(self))


# ===========================================================================
# 包发现 / 基本信息
# ===========================================================================

def collect_packages(target) -> list[Path]:
    import os
    t = Path(target)
    from m4p_source import is_source
    if is_source(t):
        return [t]
    if not t.is_dir():
        return []
    found = []
    for root, dirs, files in os.walk(t, followlinks=False):
        for name in list(dirs):
            if name.lower().endswith('.movpkg'):
                found.append(Path(root) / name)
                dirs.remove(name)  # 包内部不再递归，避免重复扫描分片。
        found.extend(Path(root) / name for name in files if Path(name).suffix.casefold() in ('.movpkg', '.m4p'))
    return sorted(found, key=lambda p: str(p).casefold())


def package_key_uris(pkg_dir: Path) -> list[str]:
    uris: list[str] = []
    for m3u8 in Path(pkg_dir).rglob('*.m3u8'):
        try:
            txt = m3u8.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        for line in txt.splitlines():
            if line.startswith('#EXT-X-KEY'):
                m = re.search(r'URI="([^"]+)"', line)
                if m and m.group(1) not in uris:
                    uris.append(m.group(1))
    return uris


def pick_key_uri(uris: list[str]) -> str:
    return uris[-1] if uris else ''


def alac_dims(dp: bytes | None):
    """从 ALAC magic cookie 解出 (帧长, 位深, 声道, 采样率, 平均码率)。"""
    if not dp or len(dp) < 36:
        return None
    fl, cv, bd, pb, mb, kb, ch = struct.unpack_from('>IBBBBBB', dp, 12)
    mfb, abr, sr = struct.unpack_from('>III', dp, 24)
    return {'frame_length': fl, 'bit_depth': bd, 'channels': ch,
            'sample_rate': sr, 'avg_bitrate': abr, 'max_frame_bytes': mfb}


def probe_package(pkg: Path) -> dict:
    """返回一个包的完整结构信息（不联网、不解密）。"""
    pkg = Path(pkg)
    if pkg.suffix.casefold() == '.m4p':
        from m4p_source import probe
        return probe(pkg)
    info: dict = {'path': str(pkg), 'name': pkg.name, 'ok': True}
    try:
        p = MP.open_package(pkg)
        st = p.audio_stream('alac')
        raw_head = (p.root / (st.directory or st.stream_id) / st.init_path).read_bytes() if st.init_path else b''
        ii, _ = V3MP4.parse_init(raw_head) if raw_head else (None, 0)
        ti = None
        if ii:
            ti = ii.tracks.get(1) or next(iter(ii.tracks.values()))
        dims = alac_dims(ti.decoder_params) if ti else None
        # 样本铺设一致性
        raw = MP.assemble_encrypted(p, st)
        _, pos = V3MP4.parse_init(raw)
        seq = n_samples = 0
        mismatches = []
        while True:
            poll()
            frag, pos = V3MP4.parse_next_fragment(raw, pos, seq)
            if frag is None:
                break
            tot = sum(s.length for s in frag.samples)
            if tot != len(frag.mdat_payload):
                mismatches.append(seq)
            n_samples += len(frag.samples)
            seq += 1
        dur = sum(s.duration for s in st.segments)
        expected = None
        if dims and dims['sample_rate']:
            expected = n_samples * dims['frame_length'] / dims['sample_rate']
        info.update(
            stream=st.stream_id, kind=st.kind, complete=st.complete,
            segments=len(st.segments), fragments=seq, samples=n_samples,
            duration=dur, encrypted_bytes=st.init_len + sum(s.length for s in st.segments),
            codec=(ti.codec if ti else None), scheme=(ti.scheme_type if ti else None),
            iv_size=(ti.iv_size if ti else None),
            crypt_bb=(ti.crypt_byte_block if ti else None),
            skip_bb=(ti.skip_byte_block if ti else None),
            dims=dims, expected_duration=expected,
            tiling_ok=not mismatches, tiling_bad_frags=mismatches[:5],
            key_uris=package_key_uris(pkg), key_uri_used=pick_key_uri(package_key_uris(pkg)),
            streams=[{'id': s.stream_id, 'kind': s.kind, 'complete': s.complete,
                      'bandwidth': s.peak_bandwidth, 'segments': len(s.segments)}
                     for s in p.streams],
        )
    except Exception as e:
        info.update(ok=False, error=f'{type(e).__name__}: {e}')
    return info


def spec_text(info: dict) -> str:
    d = info.get('dims')
    if not d:
        return info.get('codec') or '?'
    if d['bit_depth'] > 16 or d['sample_rate'] > 48000:
        hi = '  <<< HI-RES'
    elif d['bit_depth'] == 16 and d['sample_rate'] == 44100:
        hi = '  (CD 级 16/44.1)'
    else:
        hi = f"  (标准无损 {d['bit_depth']}/{d['sample_rate']/1000:g}kHz)"
    return (f"{info.get('codec')} {d['bit_depth']}bit/{d['sample_rate']}Hz/{d['channels']}ch"
            f"  帧长={d['frame_length']}  平均码率={d['avg_bitrate']}{hi}")


# ===========================================================================
# 密钥源
# ===========================================================================

def template_from_wrapper(url: str, adam_id: str, uri: str) -> str:
    q = urllib.parse.urlencode({'adamId': str(adam_id), 'uri': uri})
    body = json.loads(read_url(f'{url.rstrip("/")}/key?{q}', timeout=60, limit=4 * 1024 * 1024))
    if isinstance(body, dict) and body.get('code') not in (0, None):
        raise RuntimeError(f'code={body.get("code")} msg={body.get("msg")}')
    data = body.get('data', body) if isinstance(body, dict) else body
    if not isinstance(data, dict) or 'ctx' not in data:
        raise RuntimeError(f'返回体不含 ctx: {str(data)[:160]}')
    return json.dumps(data)


# 预共享模板与内容无关，但**句柄不能跨线程共享**：批量并发（--jobs>1）时
# 多线程共用同一个 temari 句柄会把解密状态搞坏（实测：前 2 首成功、之后全挂）。
# 所以这里只缓存模板 JSON 文本，每个解密器各建各的句柄。
_PRESHARE_JSON_CACHE: dict[str, str] = {}


def _preshare_decryptor(wrapper: str):
    """取本账号的「预共享(preshare)」模板 —— 必须用 adamId=0，
    否则 wrapper 会拒绝 P000000000 这个 key URI。"""
    key = wrapper.rstrip('/')
    tj = _PRESHARE_JSON_CACHE.get(key)
    if tj is None:
        tj = template_from_wrapper(wrapper, '0', PREFETCH_KEY)
        _PRESHARE_JSON_CACHE[key] = tj
    return MP.TemariDecryptor(tj)


def wrapper_status(url: str, timeout: float = 8) -> dict:
    """Distinguish a reachable HTTP listener, a valid status API and a usable account."""
    status = {'reachable': False, 'ok': False, 'ready': False, 'regions': []}
    try:
        import math
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('状态检测的超时必须是正的有限秒数')
        deadline=time.monotonic()+timeout
        with urllib.request.urlopen(url.rstrip('/') + '/status', timeout=timeout) as response:
            status.update(reachable=True, http=response.status)
            packet = read_response(response,deadline,65536)
        body = json.loads(packet)
        if not isinstance(body, dict) or type(body.get('code')) is not int:
            raise ValueError('服务状态缺少有效的业务码')
        status['code'] = body['code']
        if body['code'] != 0:
            raise ValueError('服务返回错误码 ' + str(body['code']))
        data = body.get('data')
        regions = data.get('regions') if isinstance(data, dict) else None
        if not isinstance(regions, list) or not all(isinstance(item, str) and item.strip() for item in regions):
            raise ValueError('服务状态缺少有效的地区列表')
        status.update(ok=True, ready=bool(regions), regions=regions, raw=body)
        if not regions:
            status['error'] = '服务已运行，尚未提供可用账号地区。'
    except urllib.error.HTTPError as exc:
        status.update(reachable=True, http=exc.code, error='HTTP ' + str(exc.code))
    except (OSError, ValueError, TypeError) as exc:
        status['error'] = str(exc)
    return status


def cmd_service_status(args):
    status = wrapper_status(args.wrapper or Options.load().wrapper,timeout=args.timeout)
    print(json.dumps({key: value for key, value in status.items() if key != 'raw'}, ensure_ascii=False))
    if status['ready']:
        return 0
    return 2 if status['ok'] else 3


# --- 2FA 提示识别 ---------------------------------------------------------
# lite 二进制里的原文：
#   "2FA code:"                                  <- 交互式提示（读控制台 stdin）
#   "Enter your 2FA code into %s/2fa.txt"        <- --code-from-file 模式（读 guest 内文件）
#   "2FA code timeout (60s), aborting login"
#   "credentialHandler: {title: %s, message: %s, 2FA: %s}"  <- 关键：2FA 字段可能是 false！
#
# 踩过的坑：早期版本用 r'2fa' 做匹配，结果把 `2FA: false`（索要凭据、尚未到 2FA）
# 误判成 2FA 提示，回调还阻塞了 stdout 读取 → guest 管道写满 → 登录直接卡死。
# 现在精确匹配，并显式排除 `2FA: false`。
TWOFA_PROMPT_RE = re.compile(
    r'(2fa\s*code\s*:|2fa\s*:\s*true|enter\s+your\s+2fa|requiresHSA2VerificationCode|'
    r'verification\s+code|two-factor\s+authentication|enter\s+the\s+code)', re.I)
TWOFA_NEGATIVE_RE = re.compile(r'2fa\s*:\s*false', re.I)


def is_2fa_prompt(line: str) -> bool:
    """判断一行输出是否表示"需要 2FA 验证码"。"""
    if TWOFA_NEGATIVE_RE.search(line):
        return False
    return bool(TWOFA_PROMPT_RE.search(line))


DEFAULT_LOGIN_ARGS = ['--base-dir', '/data', '--host', '0.0.0.0', '--port', '12340']


def _args_file(wrapper_dir: Path) -> Path:
    return Path(wrapper_dir) / 'qemu' / '.lite-qemu-args'


def scrub_args_file(wrapper_dir: Path, log=None) -> None:
    """清理 .lite-qemu-args 里可能残留的账号密码。

    实测行为：启动器在启动时**创建**该文件（内容 = 转发的参数，逐行），
    并在进程退出时**自动删除**它。所以正常情况下不会留痕；
    只有登录进程被强杀 / QEMU 崩溃时才会残留 —— 这正是本函数覆盖的场景：
    一旦发现里面有凭据，先覆写再删除。
    """
    f = _args_file(wrapper_dir)
    try:
        if not f.exists():
            return
        data = f.read_text(encoding='utf-8', errors='replace')
        if '--login' not in data and ':' not in data:
            return
        f.write_text('x' * max(len(data), 64) + '\n', encoding='utf-8')   # 覆写
        recycle_path(f)                                                       # 删除
        if log:
            log(f'检测到 {f.name} 残留账号信息，已覆盖敏感内容并移入回收站')
    except Exception as e:
        if log:
            log(f'! 清理 {f.name} 失败: {e}')


def wrapper_login(exe, user: str, password: str, *,
                  on_2fa_needed=None, on_log=None, overall_timeout: int = 1800,
                  extra_args: list[str] | None = None, cancel=None) -> dict:
    """用两步式流程登录 Apple 账号。

    第 1 步：启动 `wrapper-lite-qemu.exe --login user:pass`
    第 2 步：guest 里的 lite 发起登录请求 -> Apple 要求 2FA -> 控制台出现提示
             此时回调 `on_2fa_needed()` 取验证码（有 60 秒窗口），写入进程 stdin

    on_2fa_needed: 无参可调用对象，返回验证码字符串（返回 None/空表示放弃）
    """
    exe = Path(exe)
    log = on_log or (lambda *_: None)
    args = [str(exe), '--login', f'{user}:{password}']
    if extra_args:
        args += list(extra_args)

    log('启动 wrapper 登录（2FA 会在请求发出后提示）…')
    from process_owner import spawn_backend
    creation = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    proc = spawn_backend(args, cwd=str(exe.parent), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding='utf-8', errors='replace',
                            bufsize=1, creationflags=creation)

    out_lines: list[str] = []
    lock = threading.Lock()
    prompt_event = threading.Event()
    stream_done = threading.Event()
    state = {'asked': False, 'code_sent': None}

    def reader():
        """独立线程持续排空 stdout。

        必须这样：on_2fa_needed 可能阻塞几十秒去等验证码，若在读循环里直接回调，
        guest 的输出管道会写满，登录就会卡死（这是踩过的真实故障）。
        """
        try:
            for raw in proc.stdout:                      # type: ignore[union-attr]
                line = raw.rstrip('\r\n')
                if password:
                    line = line.replace(password, '[已隐藏]')
                if not line:
                    continue
                with lock:
                    out_lines.append(line)
                log('  [wrapper] ' + line)
                if not state['asked'] and is_2fa_prompt(line):
                    state['asked'] = True
                    prompt_event.set()
        except Exception:
            pass
        finally:
            stream_done.set()

    t = threading.Thread(target=reader, daemon=True)
    t.start()

    t0 = time.time()
    handled = 0
    try:
        while time.time() - t0 < overall_timeout and handled < 4:
            if cancel is not None and cancel.is_set():
                break
            if prompt_event.wait(0.5):
                prompt_event.clear()
                handled += 1
                log('>>> 检测到 2FA 提示：验证码应已推送到你的 Apple 设备。')
                code = None
                if on_2fa_needed is not None:
                    waiting = time.time()
                    code = on_2fa_needed()
                    t0 += time.time() - waiting
                if code:
                    code = str(code).strip()
                    state['code_sent'] = code
                    try:
                        assert proc.stdin is not None
                        proc.stdin.write(code + '\n')
                        proc.stdin.flush()
                        log('已把验证码写入 guest 控制台，等待登录结果…')
                    except Exception as e:
                        log(f'! 写入验证码失败: {e}')
                else:
                    log('! 未提供验证码，登录可能失败。')
                continue
            if stream_done.is_set():
                break
        if cancel is not None and cancel.is_set():
            stop_owned_process(proc,log)
        try:
            proc.wait(timeout=90)
        except subprocess.TimeoutExpired:
            log('! 登录进程未在预期时间内退出，终止。')
            stop_owned_process(proc,log)
    except Exception as e:
        log(f'! 登录过程异常: {type(e).__name__}: {e}')
    finally:
        try:
            if proc.poll() is None:
                stop_owned_process(proc,log)
        except (OSError,RuntimeError,subprocess.SubprocessError) as exc:
            log('本次服务进程尚未确认退出：'+str(exc))
        t.join(timeout=5)
        scrub_args_file(exe.parent, log)

    body = '\n'.join(out_lines)
    # 成功判据必须看 wrapper 自己的成功标志，不能用泛化的 fail 关键字：
    # QEMU 在 WHPX 不可用时会打印 "failed to initialize whpx, falling back to tcg"，
    # 那是每次都会出现的无害回退，曾被误判成登录失败。
    succeeded = bool(re.search(r'(?i)login successful', body)) or \
                bool(re.search(r'(?i)token cache saved', body)) or \
                bool(re.search(r'(?i)account info cached successfully', body))
    hard_fail = bool(re.search(
        r'(?i)(login failed|auth error|incorrect password|invalid account|'
        r'no such account|bad credentials|verification failed)', body))
    ok = succeeded and not hard_fail and proc.returncode == 0
    return {'ok': ok, 'returncode': proc.returncode, 'output': body,
            'twofa_prompted': state['asked'], 'code_sent': bool(state['code_sent']),
            'succeeded_marker': succeeded}


def wrapper_streaming_key_uri(wrapper: str, adam_id: str) -> str | None:
    q = urllib.parse.urlencode({'adamId': str(adam_id)})
    body = json.loads(read_url(f'{wrapper.rstrip("/")}/m3u8?{q}', timeout=60, limit=4 * 1024 * 1024))
    if isinstance(body, dict) and body.get('code') not in (0, None):
        raise RuntimeError(f'code={body.get("code")} msg={body.get("msg")}')
    data = body.get('data', body) if isinstance(body, dict) else body
    text = data if isinstance(data, str) else json.dumps(data)
    uris = re.findall(r'URI="(skd://[^"]+)"', text)
    real = [u for u in uris if u != PREFETCH_KEY]
    return (real or uris or [None])[-1]


# --- 按分片自动选密钥 ------------------------------------------------------
# 实测发现（Apple Music 离线包 .movpkg）：**第 0 个分片用「预共享(preshare)密钥」加密，
# 从第 1 个分片起用「内容密钥」**。HLS 播放列表里两条 EXT-X-KEY 的语义是
# "预共享 key 先顶上，随后切内容 key"，而不是普通的"后者覆盖前者"。
# 只按一种 key 解 → 第 0 片全错（161 个样本），其余全对。
#
# temari 的解密是**逐样本无状态**的（同一模板解单个样本 == 在序列中解该样本），
# 所以可以安全地按分片切换模板。

def _looks_decrypted(sample: bytes, codec: str) -> bool:
    """判断解出来的样本是否像合法帧头 —— 用来在候选密钥里挑对的那个。"""
    if not sample:
        return False
    c = (codec or '').lower()
    if c == 'alac':
        # ALAC 帧首 3 bit 是元素类型：0=SCE(单声道) 1=CPE(立体声)
        return (sample[0] >> 5) in (0, 1)
    if c in ('ec3', 'ac3'):
        return sample[:2] == b'\x0b\x77'
    return True


def _frame_score(sample: bytes, codec: str) -> int:
    """给"像不像正确解密的帧头"打分：强签名 10 分，弱特征 1 分，否则 0 分。

    Apple Music ALAC 立体声帧头实测：
        16bit -> 20 00 00 04 ...
        24bit -> 20 00 04 04 ...      ← 第 3 字节随位深变化！
    所以**不能**把签名写死成 `20 00 00`（那样 24bit/96kHz 的 Hi-Res 会全被判为不合法，
    打分全 0 后回退到预共享密钥，表现为"Hi-Res 解码失败"）。
    这里用 `20 00 ?? 04`（第 4 字节为 4），错误密钥蒙对的概率约 1/1600 万。
    """
    if not sample:
        return 0
    c = (codec or '').lower()
    if c == 'alac':
        if len(sample) >= 4 and sample[0] == 0x20 and sample[1] == 0x00 and sample[3] == 0x04:
            return 10
        if len(sample) >= 2 and sample[0] == 0x20 and sample[1] == 0x00:
            return 1
        return 0
    if c in ('ec3', 'ac3'):
        return 10 if sample[:2] == b'\x0b\x77' else 0
    return 1


class LazyTemari:
    """延迟创建 temari 句柄：只有真的被试探到时才去请求 /key，避免无谓的网络等待。

    若创建失败（例如 /key 返回 500），异常会被 AutoKeyDecryptor 捕获并跳过该候选。
    """

    def __init__(self, factory):
        self._factory = factory
        self._d = None
        self._err: Exception | None = None

    def decrypt_many(self, samples: list[bytes]) -> list[bytes]:
        if self._d is None:
            if self._err is not None:
                raise self._err
            try:
                self._d = self._factory()
            except Exception as e:
                self._err = e
                raise
        return self._d.decrypt_many(samples)

    def close(self):
        if self._d is not None:
            try:
                self._d.close()
            except Exception:
                pass


class AutoKeyDecryptor:
    """多模板自动选键：对每个分片试探首样本，选出能解出合法帧头的模板。"""

    def __init__(self, candidates: list, codec: str = 'alac'):
        self.candidates = [(n, d) for n, d in candidates]   # [(名字, 解密器)]
        self.codec = codec
        self.used: list[str] = []
        self.probe_fail = 0

    def decrypt_many(self, samples: list[bytes]) -> list[bytes]:
        if not samples:
            return []
        if len(self.candidates) == 1:
            name, d = self.candidates[0]
            self.used.append(name)
            return d.decrypt_many(samples)
        # 取前若干样本逐候选打分（强签名 20 00 ?? 04），选分最高者，
        # 而不是"第一个通过就用"——后者会被偶然蒙对的错误密钥骗到。
        # 优化：某候选拿到满分（每样本 10 分）即停止试探后续候选 ——
        # 后面的候选是 LazyTemari，不试探就不会去请求 /key，省一次网络往返。
        n = min(8, len(samples))
        max_score = 10 * n
        best = None
        for name, d in self.candidates:
            try:
                probes = d.decrypt_many(samples[:n])
            except Exception:
                continue
            score = sum(_frame_score(p, self.codec) for p in probes)
            if best is None or score > best[0]:
                best = (score, name, d, probes)
            if score >= max_score:
                break
        if best is None or best[0] <= 0:
            self.probe_fail += 1
            name, d = self.candidates[0]
            self.used.append(name + '(?未识别)')
            return d.decrypt_many(samples)
        score, name, d, probes = best
        self.used.append(f'{name}[分{score}]')
        rest = d.decrypt_many(samples[n:]) if len(samples) > n else []
        return list(probes) + rest

    def close(self):
        for _, d in self.candidates:
            try:
                d.close()
            except Exception:
                pass


def resolve_key_sources(opt: Options, pkg_dir: Path, adam_id: str | None,
                        log=print) -> list[tuple[str, object]]:
    """返回 [(描述, 解密器工厂)]，按优先级。工厂惰性构造，失败会被上层捕获。"""
    pkg_uri = opt.key_uri or pick_key_uri(package_key_uris(pkg_dir))
    out: list[tuple[str, object]] = []

    if opt.key_hex:
        def f_raw():
            return MP.RawKeyDecryptor(bytes.fromhex(opt.key_hex.strip()), scheme='cbcs',
                                      crypt_bb=0, skip_bb=0)
        out.append((f'raw-key({opt.key_hex[:8]}…)', f_raw))

    if opt.wrapper:
        # wrapper 路径：同时准备「内容密钥」与「预共享(preshare)密钥」多个候选，
        # 由 AutoKeyDecryptor 按分片、按帧头签名自动选择
        # （第 0 片用 preshare，其余用内容 key）。
        #
        # adamId 的讲究（实测）：
        #   · `/key` 的 adamId **必须**与 uri 里 `p<数字>` 对应；传 0 会返回 500 internal error，
        #     传别的曲目的 trackId 会得到错误的模板。
        #   · 所以优先用 **uri 里的 p-id**，其次用元数据给的 trackId —— 这样即使
        #     专辑元数据没匹配上（adamId=None）也能正常解 Hi-Res 曲目。
        def f_wrap(aid=adam_id, uri=pkg_uri or ''):
            cands = []
            ids: list[str] = []
            m = re.search(r'/p(\d+)/', uri, re.I)
            if m:
                ids.append(m.group(1))
            if aid and str(aid) not in ids:
                ids.append(str(aid))
            for pid in ids:
                cands.append((f'内容key(p{pid})',
                              LazyTemari(lambda pid=pid: MP.TemariDecryptor(
                                  template_from_wrapper(opt.wrapper, pid, uri)))))
            cands.append((f'预共享key({PREFETCH_KEY})',
                          LazyTemari(lambda: _preshare_decryptor(opt.wrapper))))
            return AutoKeyDecryptor(cands)
        out.append((f'wrapper /key  内容key+预共享自动切换 '
                    f'(adamId={adam_id or "由 URI 的 p-id 推导"})', f_wrap))

    if DEFAULT_TEMPLATE.exists():
        def f_pre():
            return MP.TemariDecryptor(DEFAULT_TEMPLATE.read_text(encoding='utf-8'))
        out.append((f'preshare template ({PREFETCH_KEY})', f_pre))

    return out


# ===========================================================================
# 核心：包 -> 输出
# ===========================================================================

class TaskCancelled(Exception):
    """用户取消；不作为密钥失败重试。"""


def check_cancel(cancel=None):
    if cancel is not None and cancel.is_set():
        raise TaskCancelled('已取消任务，已完成的文件保留。')


def build_output(pkg_dir: Path, decryptor, out_path: Path, *,
                 max_frags: int | None = None, keep_frag: bool = False,
                 log=None, cancel=None, prepared=None) -> dict:
    try:
        return _build_output_impl(pkg_dir, decryptor, out_path, max_frags=max_frags,
                                  keep_frag=keep_frag, log=log, cancel=cancel, prepared=prepared)
    finally:
        try:
            decryptor.close()
        except Exception as exc:
            if log:
                log('密钥句柄未能正常关闭：' + str(exc))


def _build_output_impl(pkg_dir: Path, decryptor, out_path: Path, *,
                 max_frags: int | None = None, keep_frag: bool = False,
                 log=None, cancel=None, prepared=None) -> dict:
    log = log or (lambda *_: None)
    stats: dict = {}
    check_cancel(cancel)
    if Path(pkg_dir).suffix.casefold() == '.m4p':
        if prepared is None:
            raise ValueError('M4P 需先通过已登录服务获取同曲 Apple 音源')
        raw = prepared.raw
        stats.update(prepared.stats)
        if isinstance(decryptor, AutoKeyDecryptor):
            decryptor.codec = prepared.stats['source_codec']
            if decryptor.codec == 'aac' and not prepared.stats.get('has_prefetch'):
                content = []
                for name, candidate in decryptor.candidates:
                    if name.startswith('内容key'):
                        content.append((name, candidate))
                    else:
                        candidate.close()
                decryptor.candidates = content
                if not content:
                    raise ValueError('AAC 音源缺少内容密钥')
    else:
        pkg = MP.open_package(pkg_dir)
        st = pkg.audio_stream('alac')
        stats.update(stream=st.stream_id, kind=st.kind, complete=st.complete,
                     segments=len(st.segments), duration=sum(s.duration for s in st.segments))
        raw = MP.assemble_encrypted(pkg, st)
    stats['encrypted_bytes'] = len(raw)

    init, pos = V3MP4.parse_init(raw)
    if init is None:
        raise RuntimeError('parse_init 失败（包开头不是 ftyp+moov）')
    ti = init.tracks.get(1) or next(iter(init.tracks.values()))
    stats.update(codec=ti.codec, scheme=ti.scheme_type, protected=ti.protected,
                 iv_size=ti.iv_size, crypt_bb=ti.crypt_byte_block, skip_bb=ti.skip_byte_block,
                 dims=alac_dims(ti.decoder_params))

    temp_dir = out_path.parent / '.movpkg-work'
    temp_dir.mkdir(parents=True, exist_ok=True)
    import os
    fd, name = tempfile.mkstemp(suffix='.frag.mp4', dir=temp_dir)
    os.close(fd)
    frag_path = Path(name)
    fd, name = tempfile.mkstemp(suffix='.m4a', dir=temp_dir)
    os.close(fd)
    tmp_out = Path(name)
    try:
        n_samples = seq = 0
        with open(frag_path, 'wb') as fh:
            fh.write(init.output_init)
            while True:
                check_cancel(cancel)
                if max_frags is not None and seq >= max_frags:
                    break
                frag, pos = V3MP4.parse_next_fragment(raw, pos, seq)
                if frag is None:
                    break
                samples = [frag.mdat_payload[s.offset:s.offset + s.length] for s in frag.samples]
                if sum(len(x) for x in samples) != len(frag.mdat_payload):
                    raise ValueError(f'分片 {seq} 样本未铺满音频数据，停止导出。')
                n_samples += len(samples)
                if isinstance(decryptor, MP.RawKeyDecryptor):
                    plains = decryptor.decrypt_many(samples, [s.iv for s in frag.samples])
                else:
                    plains = decryptor.decrypt_many(samples)
                fh.write(V3MP4.rebuild_fragment_bytes(frag, b''.join(plains)))
                seq += 1
        stats.update(fragments=seq, samples=n_samples)
        log(f'    解密 {n_samples} 样本 / {seq} 分片')

        check_cancel(cancel)
        V3DEFRAG.defragment_file_streaming(str(frag_path), str(tmp_out))
        gc.collect()
        if (ti.codec or '').lower() == 'alac':
            try:
                V3ALAC.fix_alac_end_tags(str(tmp_out))
                stats['alac_fixed'] = True
            except Exception as e:
                stats['alac_fix_error'] = str(e)
        gc.collect()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        check_cancel(cancel)
        shutil.copyfile(tmp_out, out_path)
        stats['out'] = str(out_path)
        stats['out_bytes'] = out_path.stat().st_size
        return stats
    finally:
        gc.collect()
        for p in ([frag_path] if not keep_frag else []) + [tmp_out]:
            try:
                recycle_path(p)
            except OSError as exc:
                log(f'暂存文件未能移入回收站，已保留：{p}；{exc}')


def run_media(args, *, cancel=None, timeout=7200):
    check_cancel(cancel)
    deadline = time.monotonic() + timeout
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, encoding='utf-8', errors='replace',
                          creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)) as proc:
        try:
            while True:
                check_cancel(cancel)
                if time.monotonic() >= deadline:
                    raise TimeoutError('媒体工具超时：'+Path(args[0]).name)
                try:
                    output, error = proc.communicate(timeout=.15)
                    return subprocess.CompletedProcess(args,proc.returncode,output,error)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()


def verify_audio(path, cancel=None) -> tuple[bool | None, str]:
    if not FFMPEG.is_file():
        return None, 'ffmpeg 缺失'
    p = run_media([str(FFMPEG),'-nostdin','-v','error','-i',str(path),'-map','0:a:0','-f','null','-'],cancel=cancel)
    err = p.stderr.strip()
    return (True, 'OK') if p.returncode == 0 and not err else (False, f'rc={p.returncode} {err[:300]}')


def probe_media(path, cancel=None) -> str:
    if not FFPROBE.exists():
        return ''
    p = run_media([str(FFPROBE), '-v', 'error', '-select_streams', 'a:0',
                        '-show_entries', 'stream=codec_name,sample_rate,channels,bits_per_raw_sample',
                        '-show_entries', 'format=duration,bit_rate',
                        '-of', 'default=nw=1', str(path)],
                       cancel=cancel, timeout=45)
    return ' '.join((p.stdout or '').split())


# ---------------------------------------------------------------------------
# 输出音质：把无损 ALAC 转成指定位深 / 采样率
# ---------------------------------------------------------------------------

def audio_spec(path, cancel=None) -> dict:
    """用 ffprobe 取音频的 codec / 采样率 / 位深 / 声道 / 码率。取不到时返回空 dict。"""
    spec: dict = {}
    if not FFPROBE.exists():
        return spec
    try:
        p = run_media([str(FFPROBE), '-v', 'error', '-select_streams', 'a:0',
                            '-show_entries',
                            'stream=codec_name,sample_rate,channels,bits_per_raw_sample',
                            '-show_entries', 'format=bit_rate,duration',
                            '-of', 'json', str(path)],
                           cancel=cancel, timeout=45)
        import json as _json
        data = _json.loads(p.stdout or '{}')
        stream = (data.get('streams') or [{}])[0]
        fmt = data.get('format') or {}
        for key in ('codec_name', 'sample_rate', 'channels', 'bits_per_raw_sample'):
            if stream.get(key) not in (None, '', 'N/A'):
                spec[key] = stream[key]
        for key in ('bit_rate', 'duration'):
            if fmt.get(key) not in (None, '', 'N/A'):
                spec[key] = fmt[key]
        # 统一成 int，便于比较
        for key in ('sample_rate', 'channels', 'bits_per_raw_sample', 'bit_rate'):
            if key in spec:
                try:
                    spec[key] = int(float(spec[key]))
                except (TypeError, ValueError):
                    pass
    except TaskCancelled:
        raise
    except Exception as exc:
        spec['error'] = str(exc)
    return spec


def transcode_quality(src, dst, quality: str = '16/48000',
                      *, log=print, cancel=None) -> dict:
    """按**单个音质档位**处理：源不高于档位就不转换，高于才转成该档位。

    规则（与 UI 文案一致）：
      · `quality='auto'` → 无损源保持规格；AAC 源转为同采样率 24bit ALAC。
      · 否则把源与档位都折算成 `score = 采样率 × 位深` 比较：
          - 源 score **≤** 档位 score → **不转换**（源音质低于或等于所选档位）
          - 源 score **>** 档位 score → 用 ffmpeg 重编码为 ALAC，**输出恰好等于该档位**
      · 转码后会用 ffprobe 复核位深/采样率是否与档位一致，并用 ffmpeg 复核可解码。
      · AAC 来源始终转为所选规格的 ALAC，不能恢复 AAC 已损失的信息。

    例（档位 16bit/48kHz）：
      · 24bit/96kHz 源 → 2,304,000 > 768,000 → 转成 16bit/48kHz
      · 16bit/44.1kHz 源 → 705,600 ≤ 768,000 → 不转换
      · 16bit/48kHz  源 → 相等 → 不转换
    """
    src, dst = Path(src), Path(dst)
    info: dict = {'converted': False, 'quality': str(quality or 'auto'), 'src': audio_spec(src,cancel)}
    if not info['src'].get('codec_name'):
        return dict(info, error='无法探测源音频规格。')
    target = parse_quality(quality)
    needs_alac = info['src'].get('codec_name') == 'aac'
    if target is None and needs_alac:
        target = (24, int(info['src'].get('sample_rate') or 44100))
    if target is None:
        info['reason'] = '档位为 auto：保持源规格'
        return info
    if not FFMPEG.exists():
        info['error'] = 'ffmpeg 缺失，无法转换音质'
        return info
    check_cancel(cancel)
    base = info['src']
    src_bits = int(base.get('bits_per_raw_sample') or 16)
    src_rate = int(base.get('sample_rate') or 44100)
    tgt_bits, tgt_rate = target
    src_score = quality_score(src_bits, src_rate)
    tgt_score = quality_score(tgt_bits, tgt_rate)
    info.update(target={'bits': tgt_bits, 'sample_rate': tgt_rate},
                src_score=src_score, target_score=tgt_score)
    if src_score <= tgt_score and not needs_alac:
        info['reason'] = (f'源 {src_bits}bit/{src_rate}Hz 不高于档位 '
                          f'{tgt_bits}bit/{tgt_rate}Hz，保持原样')
        log(f'    音质: 源 {src_bits}bit/{src_rate}Hz 不高于档位 '
            f'{tgt_bits}bit/{tgt_rate}Hz，不转换')
        return info

    log((f'    AAC 来源转为 ALAC（不代表音质提升）→ ' if needs_alac else
         f'    音质: 源 {src_bits}bit/{src_rate}Hz 高于档位 → 转为 ')
        + f'{tgt_bits}bit/{tgt_rate}Hz')

    fmt = 's16p' if tgt_bits <= 16 else 's32p'
    args = [str(FFMPEG), '-y', '-v', 'error', '-i', str(src), '-map', '0:a:0',
            '-c:a', 'alac', '-sample_fmt', fmt, '-ar', str(tgt_rate), str(dst)]
    check_cancel(cancel)
    proc = run_media(args, cancel=cancel)
    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size < 1024:
        info['error'] = (proc.stderr or '').strip()[:300] or f'ffmpeg 返回 {proc.returncode}'
        try:
            if dst.exists():
                recycle_path(dst)
        except Exception:
            pass
        return info
    info['converted'] = True
    info['dst'] = audio_spec(dst,cancel)
    # 用 ffmpeg 复核转码结果确实能解码、且规格如预期
    ok, detail = verify_audio(dst, cancel=cancel)
    info['verified'] = ok
    if ok is not True:
        info['error'] = f'转码后校验失败: {detail}'
        return info
    got = info['dst']
    if got.get('bits_per_raw_sample') != tgt_bits or got.get('sample_rate') != tgt_rate:
        info['error'] = (f'转码后规格不符：期望 {tgt_bits}bit/{tgt_rate}Hz，'
                         f"实得 {got.get('bits_per_raw_sample')}bit/{got.get('sample_rate')}Hz")
        return info
    return info


# ===========================================================================
# Apple 公开目录：专辑元数据 / 封面 / 逐曲 adamId
# ===========================================================================

def fetch_album_meta(album_id: str, country: str = 'jp') -> tuple[dict, dict]:
    """公开目录结果缓存 24 小时；缓存不影响以 trackId 识别的主路径。"""
    if not re.fullmatch(r'[0-9]{1,20}', str(album_id)) or not re.fullmatch(r'[a-z]{2}', country):
        raise ValueError('专辑 ID 应为数字，地区应为两位小写代码。')
    cache = state_root() / 'cache' / 'album-meta' / (str(album_id) + '-' + country + '.json')
    if cache.exists() and time.time() - cache.stat().st_mtime < 86400:
        try:
            data = json.loads(cache.read_text(encoding='utf-8'))
            return {tuple(k): v for k, v in data['tracks']}, data['common']
        except (ValueError, KeyError, TypeError):
            pass
    tracks, common = _fetch_album_meta_live(album_id, country)
    cache.parent.mkdir(parents=True, exist_ok=True)
    with operation_lock(cache):atomic_json(cache,dict(tracks=[[list(k),v] for k,v in tracks.items()],common=common))
    return tracks, common


def _fetch_album_meta_live(album_id: str, country: str = 'jp') -> tuple[dict, dict]:
    url = f'https://itunes.apple.com/lookup?id={album_id}&entity=song&country={country}&limit=400'
    data=json.loads(read_url(url,limit=8*1024*1024))
    if not data.get('results'):
        raise RuntimeError(f'lookup 无结果 (id={album_id}, country={country})')
    tracks: dict = {}
    common: dict = {}
    for it in data['results']:
        if it.get('wrapperType') == 'collection':
            common = {'album': it.get('collectionName'), 'album_artist': it.get('artistName'),
                      'genre': it.get('primaryGenreName'),
                      'date': (it.get('releaseDate') or '')[:4],
                      'copyright': it.get('copyright'), 'track_count': it.get('trackCount'),
                      'collection_id': it.get('collectionId'), 'artwork': it.get('artworkUrl100')}
        elif it.get('wrapperType') == 'track':
            key = (int(it.get('discNumber') or 1), int(it.get('trackNumber') or 0))
            tracks[key] = {'title': it.get('trackName'), 'artist': it.get('artistName'),
                           'album_artist': it.get('collectionArtistName') or it.get('artistName'),
                           'album': it.get('collectionName'), 'genre': it.get('primaryGenreName'),
                           'date': (it.get('releaseDate') or '')[:4],
                           'disc': key[0], 'track': key[1], 'disc_count': it.get('discCount'),
                           'track_count': it.get('trackCount'), 'copyright': it.get('copyright'),
                           'trackId': it.get('trackId'), 'collection_id': it.get('collectionId')}
    return tracks, common


# 日文（平假名 / 片假名 / 汉字 / 半角片假名）。
# 用途：Apple 的 collection 条目有时把日文专辑名返回成**罗马音**，
# 而 track 条目的 collectionName 才是日文原名。写标签/建目录时应优先原名。
_JP_RE = re.compile(r'[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]')

# 不能当作"艺人名"参与日文优先判断的值
_GENERIC_ARTISTS = {'various artists', 'compilations', 'various', 'unknown artist'}


def contains_japanese(text: str) -> bool:
    """文本里是否含日文字符。"""
    return bool(_JP_RE.search(str(text or '')))


def choose_native_album_name(candidates, fallback: str = '') -> str:
    """多个候选专辑名里，**优先含日文的那个**（避免日文专辑写成罗马音）。

    实测（84 张专辑里有 7 张）：
        collection: `Chiisana Jibun to Ookina Sekai` / track: `小さな自分と大きな世界`
        collection: `Aimai Elegy`                     / track: `愛迷エレジー+`
    参数 candidates 建议按"权威程度"排序（track 条目的名字在前）。
    """
    cands = [str(c).strip() for c in candidates if c and str(c).strip()]
    if not cands:
        return fallback
    for c in cands:
        if contains_japanese(c):
            return c
    return cands[0]


def choose_native_artist(current: str, alternatives) -> str:
    """艺人名同理，但更保守：只在**当前是纯拉丁**且候选是日文时才替换。

    `Various Artists` / `Compilations` 这类通用值不参与替换。
    """
    cur = str(current or '').strip()
    if cur and contains_japanese(cur):
        return cur
    if cur and cur.lower() in _GENERIC_ARTISTS:
        return cur
    for alt in alternatives:
        alt = str(alt or '').strip()
        if alt and contains_japanese(alt) and alt.lower() not in _GENERIC_ARTISTS:
            return alt
    return cur


def _norm_txt(s: str) -> str:
    """归一化文本，便于中英日混杂时做包含比较。

    **只保留字母/数字/汉字**（`\\w` 在 Unicode 模式下含 CJK，但**也含下划线**，
    所以必须显式排掉 `_`），把空格、标点、`*`、`_`、`☆`、`$`、破折号等一律去掉 ——
    否则 `All I Need * - EP` 与 `All I Need _ - EP` 会因为一个符号判为不相似。
    """
    return re.sub(r'[\W_]', '', (s or ''), flags=re.UNICODE).lower()


def _name_similar(a: str, b: str) -> bool:
    """专辑名是否相似 —— **只认归一化后的包含关系**。

    为什么不看字符重合度：英文字母就那 26 个，
    `The Orange Box (Original Soundtrack` 与 `Still Alive (From ... Scream VI) - Single`
    的字符重合度也能超过 0.55，会误接受一张完全无关的专辑。
    包含关系则在实测样本上全部判对：
      `All I Need _ - EP`      ⊂ `All I Need * - EP`
      `...Vol.1「ラ レヴ`       ⊂ `...Vol.1「ラ レヴュー ド マチネ」`（也容忍截断）
      `The Orange Box (...`    ⊄ `Still Alive ... - Single`  → 正确否决
    """
    na, nb = _norm_txt(a), _norm_txt(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if na in nb or nb in na:
        return min(len(na), len(nb)) >= 6
    return False


def _title_hits(ntitles: set[str], album_titles: set[str]) -> int:
    """统计包名里的曲目有多少能在候选专辑里找到。

    **容忍截断**：Windows 路径长度限制会把文件夹名/文件名截掉尾巴
    （实测 `Flashbang dance (feat. n0thing) - S`、`... Vol. 2 (Orig`），
    所以除了全等，还比对「短串是否为长串前缀」（至少 8 字符）。
    """
    hit = 0
    for nt in ntitles:
        if not nt:
            continue
        for at in album_titles:
            if not at:
                continue
            if nt == at:
                hit += 1
                break
            k = min(len(nt), len(at))
            if k >= 8 and nt[:k] == at[:k]:
                hit += 1
                break
            if len(nt) >= 8 and nt in at:
                hit += 1
                break
            if len(at) >= 8 and at in nt:
                hit += 1
                break
    return hit


def track_titles_from_pkgs(pkgs) -> list[str]:
    """从包名取曲目标题：`1-01 タイトル.movpkg` / `01 タイトル.movpkg` -> `タイトル`。

    这是识别专辑时**最可靠的校验信号**（比曲目数强得多）。
    """
    out = []
    for p in pkgs:
        n = Path(p).stem if Path(p).suffix.casefold() in ('.movpkg','.m4p') else Path(p).name
        m = re.match(r'^\d+(?:-\d+)?\s+(.*)$', n)
        out.append(m.group(1) if m else n)
    return out


def search_album_candidates(query: str, country: str = 'jp', want_tracks: int | None = None,
                            artist: str | None = None, limit: int = 25) -> list[dict]:
    """按关键词搜索专辑，返回**按匹配分排序的候选列表**（不直接定案）。

    打分同时考虑：曲目数吻合、专辑名相似度、**艺人名吻合**。
    以前只用专辑名打分，导致 `Ave Mujica\\Completeness` 被认成
    `My Completeness - EP / Thirsty Merc` —— 元信息全错。
    """
    url = ('https://itunes.apple.com/search?term=' + urllib.parse.quote(query)
           + f'&entity=album&country={country}&limit={limit}')
    data=json.loads(read_url(url,limit=8*1024*1024))
    qn = _norm_txt(query)
    an = _norm_txt(artist or '')
    out: list[dict] = []
    for it in data.get('results', []):
        if it.get('wrapperType') != 'collection':
            continue
        score = 0
        if want_tracks and it.get('trackCount') == want_tracks:
            score += 100
        cn = _norm_txt(it.get('collectionName'))
        if cn and (cn in qn or qn in cn):
            score += 50
        score += min(len(set(cn) & set(qn)), 40)
        cn_artist = _norm_txt(it.get('artistName'))
        if an:
            if an in cn_artist or cn_artist in an:
                score += 200                 # 艺人吻合是最强信号
            else:
                score -= 150                 # 艺人明显不符则重罚
        out.append({'album_id': str(it.get('collectionId')),
                    'name': it.get('collectionName'), 'artist': it.get('artistName'),
                    'track_count': it.get('trackCount'), 'score': score})
    out.sort(key=lambda x: -x['score'])
    if not out:
        raise RuntimeError(f'搜索无结果: {query}')
    return out


def search_album(query: str, country: str = 'jp', want_tracks: int | None = None) -> dict:
    """按专辑名搜索，返回得分最高的候选（保留原接口）。"""
    return search_album_candidates(query, country, want_tracks)[0]


def resolve_album(opt: Options, folder: Path, log=print) -> dict:
    """确定专辑元数据：优先 --album-id；否则「艺人+专辑名」搜索并用**曲目标题**交叉核对。

    核对方式：从包文件名取出曲目标题，与候选专辑的曲目名做归一化比对，
    命中数最多者胜出。这样即使有同名专辑也能挑对。
    """
    folder = Path(folder)
    pkgs = collect_packages(folder)
    want = len(pkgs) if pkgs else None
    ntitles = {_norm_txt(t) for t in track_titles_from_pkgs(pkgs) if t}
    # 上级目录 = 专辑艺人（Compilations 之类是 Apple 的分组目录，不能当艺人）
    par = folder.parent
    artist = par.name if par and par.name not in (
        'Music', 'iTunes Media', 'Compilations', 'Music (Local)', '') else None
    note = ''
    album_id = (opt.album_id or '').strip()
    if not album_id:
        import ui_support
        album_id = ui_support.mapped_album(opt.album_map, folder, pkgs) or ''

    def _cover_of(common):
        import ui_support as U
        return U.load_album_cover({'common':common},folder,opt,log=log).get('cover')

    if not album_id and opt.auto_album:
        # ① 首选：包内 catalog ID（trackId）→ collectionId，**确定性**，无需搜索。
        #    这是本项目最重要的优化：Apple 把 trackId 写在包内 boot.xml 的资源 URL 里
        #    （`..._A1807242081_audio_en_gr4608_alac.m3u8`），lookup 一次就得到权威专辑。
        try:
            import catalog_id as CID
            got = CID.resolve_package(pkgs[0]) if pkgs else None
            if got and got.get('collection_id'):
                cid = got['collection_id']
                # 一致性校验：同一目录下的包应指向同一张专辑
                bad = []
                for p2 in pkgs[1:]:
                    g2 = CID.resolve_package(p2)
                    if g2 and g2.get('collection_id') and g2['collection_id'] != cid:
                        bad.append((p2.name, g2['collection_id']))
                if bad:
                    individual = {}
                    for path in pkgs:
                        item = CID.resolve_package(path)
                        if not item or not item.get('track_id'):
                            raise ValueError('混放目录含无法区分专辑的曲目：' + path.name)
                        tr, cm = CID.as_album_from_track(item)
                        individual[str(path.resolve())] = dict(album_id=item['collection_id'],tracks=tr,common=cm,cover=_cover_of(cm))
                    return dict(per_package=individual,tracks={},common={},cover=None,note='mixed-catalog')
                tracks, common = fetch_album_meta(cid, got.get('country') or opt.country)
                # 有些专辑（Apple Music 独占/流媒体专属）的 lookup **只返回 collection、
                # 不返回曲目表**。此时用每个包自己的 track lookup 把曲目补出来 ——
                # 这些正是我们要写标签的文件，信息是权威且足够的（含封面/艺人/年份/版权）。
                per = []
                for p2 in pkgs:
                    g2 = CID.resolve_package(p2)
                    if g2 and g2.get('collection_id') == cid:
                        per.append(g2)
                if not tracks and per:
                    log(f'    该专辑 lookup 不返回曲目表（{len(per)} 个包），'
                        f'改用单曲 lookup 拼装元数据')
                for g2 in per:
                    t2, c2 = CID.as_album_from_track(g2)
                    for k2, v2 in t2.items():
                        tracks.setdefault(k2, v2)
                    if not common:
                        common = c2
                # ---- 日文专辑优先用原名，避免写成罗马音 ----
                # Apple 的 collection 条目有时返回罗马音，而 track 条目的 collectionName
                # 才是日文原名（实测 7/84 张专辑属于这种情况）。
                # track 条目的名字排在前面，所以会优先采用它。
                common = dict(common or {})
                native_album = choose_native_album_name(
                    [g2.get('album') for g2 in per] + [common.get('album'), folder.name])
                if native_album and native_album != common.get('album'):
                    log(f'    专辑名: {common.get("album")!r} → {native_album!r}'
                        f'（优先日文原名，而非罗马音）')
                    common['album'] = native_album
                native_artist = choose_native_artist(
                    common.get('album_artist'), [g2.get('album_artist') for g2 in per])
                if native_artist and native_artist != common.get('album_artist'):
                    log(f'    专辑艺人: {common.get("album_artist")!r} → {native_artist!r}'
                        f'（优先日文原名，而非罗马音）')
                    common['album_artist'] = native_artist
                log(f"    catalog ID: trackId={got['track_id']} -> albumId={cid} "
                    f"[{common.get('album')} / {common.get('album_artist')}]"
                    f"  曲目表={len(tracks)}")
                return {'album_id': cid, 'tracks': tracks, 'common': common,
                        'cover': _cover_of(common), 'note': 'catalog-id',
                        'track_hint': got}
            elif got and got.get('error'):
                log(f"    {got['error']}")
        except ValueError:
            raise
        except Exception as e:
            log(f'    catalog ID 解析失败（回退到搜索）: {type(e).__name__}: {e}')

        # ② 回退：「艺人+专辑名」搜索并用**曲目标题**交叉核对（仅当包内没有可用 ID 时）
        raw_titles = track_titles_from_pkgs(pkgs)
        queries = ([f'{artist} {folder.name}'] if artist else []) + [folder.name]
        if raw_titles:
            queries.append(f'{raw_titles[0]}' + (f' {artist}' if artist else ''))

        def _collect(qs):
            got, err = [], None
            for q in qs:
                poll()
                try:
                    got += search_album_candidates(q, opt.country, want, artist)
                except Exception as e:
                    err = e
            return got, err

        cands, err = _collect(queries)
        seen, uniq = set(), []
        for c in sorted(cands, key=lambda x: -x['score']):
            if c['album_id'] in seen:
                continue
            seen.add(c['album_id'])
            uniq.append(c)

        def _verify(pool):
            best = None
            for c in pool[:4]:                  # 只核对前几个候选，避免过多请求
                try:
                    tracks, common = fetch_album_meta(c['album_id'], opt.country)
                except Exception:
                    continue
                at = {_norm_txt(v.get('title')) for v in tracks.values()}
                hit = _title_hits(ntitles, at)
                n = len(ntitles) or 1
                ratio = hit / n
                cnt = len(tracks)
                count_ok = (want is None) or cnt == want
                name_ok = _name_similar(folder.name, c['name'])
                # 接受门槛（宁缺毋滥）：
                #   ① 曲名命中率 ≥60% 且 专辑名相似
                #   ② 或曲名全中 且 曲目数吻合 且 包数 ≥2
                # 这样能挡掉「同名不同曲的 Single」（如 Cyberpunk 2077 只命中 1/3）
                # 和「标题碰巧相同但专辑名不符」的情况（如 The Orange Box）。
                if not ((ratio >= 0.6 and name_ok)
                        or (ratio >= 1.0 and count_ok and len(ntitles) >= 2)):
                    log(f"    否决候选: {c['name']} / {c['artist']}"
                        f"（曲名 {hit}/{n}，专辑名相似={name_ok}，曲目数 {cnt}/{want}）")
                    continue
                total = hit * 1000 + c['score'] + (200 if count_ok else 0)
                c.update(tracks=tracks, common=common, title_hit=hit, _total=total)
                if best is None or total > best['_total']:
                    best = c
            return best

        best = _verify(uniq)
        if best is None and raw_titles and len(uniq) < 4:
            first_new = len(uniq)
            more, _ = _collect([raw_titles[0]])
            for c in sorted(more, key=lambda x: -x['score']):
                if c['album_id'] not in seen:
                    seen.add(c['album_id'])
                    uniq.append(c)
            best = _verify(uniq[first_new:])
        if best is None and not uniq:
            note = f'自动识别失败: {err or "没有候选"}'
            log('    ' + note)
            return {'album_id': '', 'tracks': {}, 'common': {}, 'cover': None, 'note': note}
        if best is None:
            note = '自动识别失败: 候选都不匹配（曲名对不上），改用文件名/目录名写标签'
            log('    ' + note)
            return {'album_id': '', 'tracks': {}, 'common': {}, 'cover': None, 'note': note}
        log(f"    自动识别: {best['name']} / {best['artist']} "
            f"({best['track_count']} 首, 匹配分 {best['score']}, "
            f"曲名命中 {best['title_hit']}/{len(ntitles) or '?'})")
        return {'album_id': best['album_id'], 'tracks': best['tracks'],
                'common': best['common'], 'cover': _cover_of(best['common']),
                'note': 'auto'}

    if not album_id:
        return {'album_id': '', 'tracks': {}, 'common': {}, 'cover': None, 'note': note}
    tracks, common = fetch_album_meta(album_id, opt.country)
    if not opt.force_album_id:
        import ui_support
        ui_support.validate_album(pkgs, tracks)
    return {'album_id': album_id, 'tracks': tracks, 'common': common,
            'cover': _cover_of(common), 'note': note}


APPLE_ART_MAX = 1400          # Apple 原图上限（实测请求 3000 只会拿回 1400，再大就是放大）


def artwork_url(common: dict, size: int = 800) -> str | None:
    url = (common or {}).get('artwork') or ''
    if not url:
        return None
    size = max(64, min(int(size), APPLE_ART_MAX))
    return re.sub(r'/\d+x\d+bb\.jpg$', f'/{size}x{size}bb.jpg', url)


def normalize_cover(data: bytes, size: int) -> bytes:
    """把封面统一成 size×size 的 JPEG（方形裁切 + 高质量重编码）。

    Apple 的 `bb` 变体本来就是方形，但为了「张张一致」这里再做一次严格归一：
    无论源图实际返回什么尺寸/格式，最终都落在 size×size。失败则退回原始字节。
    """
    try:
        import io
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(data))
        im = ImageOps.exif_transpose(im)
        if im.mode not in ('RGB', 'L'):
            im = im.convert('RGB')
        im = ImageOps.fit(im, (size, size), method=Image.LANCZOS, centering=(0.5, 0.5))
        buf = io.BytesIO()
        im.save(buf, format='JPEG', quality=95, optimize=True, progressive=True)
        return buf.getvalue()
    except Exception:
        return data


def fetch_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    return read_url(req)


def write_tags(path: Path, meta: dict, cover: bytes | None) -> None:
    from mutagen.mp4 import MP4, MP4Cover
    m = MP4(str(path))
    if m.tags is None:
        m.add_tags()
    t = m.tags
    for k, v in (('\xa9nam', meta.get('title')), ('\xa9ART', meta.get('artist')),
                 ('aART', meta.get('album_artist')), ('\xa9alb', meta.get('album')),
                 ('\xa9gen', meta.get('genre')), ('\xa9day', meta.get('date')),
                 ('cprt', meta.get('copyright'))):
        if v:
            t[k] = [str(v)]
    if meta.get('track'):
        t['trkn'] = [(int(meta['track']), int(meta.get('track_count') or 0))]
    if meta.get('disc'):
        t['disk'] = [(int(meta['disc']), int(meta.get('disc_count') or 0))]
    if cover:
        fmt = MP4Cover.FORMAT_PNG if cover[:8] == b'\x89PNG\r\n\x1a\n' else MP4Cover.FORMAT_JPEG
        t['covr'] = [MP4Cover(cover, imageformat=fmt)]
    m.save()


# ===========================================================================
# 单曲完整流程（GUI 与 CLI 共用）
# ===========================================================================

_BAD_PATH_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')


def safe_component(name: str, fallback: str = 'Unknown') -> str:
    """把专辑/艺人名转成合法的 Windows 路径片段。

    注意：iTunes 的专辑名可能含 `/` 等非法字符
    （例如 `'S/' The Way / Sophie - Single`），必须替换掉，
    否则建目录会失败（Apple 自己在下载目录里是把 `/` 换成 `_`）。
    """
    s = _BAD_PATH_CHARS.sub('_', str(name or '')).strip()
    s = re.sub(r'\s+', ' ', s).strip(' .')
    return s[:120] or fallback


def album_dest_dir(out_root: Path, album: dict, meta: dict, mode: str = 'album') -> Path:
    """按指定模式组织输出目录。

    mode:
        'off'          -> 直接放 out_root（旧行为）
        'album'        -> out_root/<专辑>              ← 默认
        'artist_album' -> out_root/<专辑艺人>/<专辑>   （Apple 自己的布局）
    """
    root = Path(out_root)
    common = (album or {}).get('common') or {}
    alb = common.get('album') or meta.get('album') or ''
    m = (mode or 'album')
    if isinstance(m, bool):                    # 兼容旧布尔值
        m = 'album' if m else 'off'
    if m == 'off':
        return root
    if m == 'artist_album':
        artist = (common.get('album_artist') or common.get('artist')
                  or meta.get('artist') or '')
        return root / safe_component(artist, '未知艺人') / safe_component(alb, '未知专辑')
    return root / safe_component(alb, '未知专辑')


def is_clear_package(pkg):
    try:
        package=MP.open_package(pkg)
        stream=package.audio_stream('alac')
        raw=(package.root/(stream.directory or stream.stream_id)/stream.init_path).read_bytes()
        init,_=V3MP4.parse_init(raw)
        return bool(init and init.tracks and all(not t.scheme_type for t in init.tracks.values())
                    and b'sinf' not in raw and b'enca' not in raw)
    except (OSError,ValueError,TypeError,AttributeError,RuntimeError):
        return False


def decrypt_one_track(pkg: Path, out_dir: Path, opt: Options, album=None, *, log=print,
                      max_frags=None, cancel=None) -> dict:
    with task_scope(cancel):
        return _decrypt_one_track_outer(pkg, out_dir, opt, album=album, log=log, max_frags=max_frags, cancel=cancel)


def _decrypt_one_track_outer(pkg: Path, out_dir: Path, opt: Options, album=None, *, log=print,
                             max_frags=None, cancel=None) -> dict:
    import ui_support as U
    from dataclasses import replace
    from uuid import uuid4
    pkg, root = Path(pkg).resolve(), Path(out_dir).resolve()
    record = dict(path=str(pkg), name=pkg.name, ok=False)
    try:
        ensure_separate(pkg,root)
        check_cancel(cancel)
        source_hash = package_digest(pkg,cancel)
        album = U.load_album_cover(U.album_for(pkg,album),pkg.parent,opt,log=log)
        final = U.output_path(pkg,root,opt,album)
        if max_frags is not None and max_frags < 1:
            raise ValueError('分片数必须为正整数。')
        prior_hash=None
        requested={k:getattr(opt,k) for k in ('out_quality','cover','cover_size','prefer_local_cover','lyrics','album_id','filename_format','disc_subdirs','organize')}
        if max_frags is None:
            with operation_lock(root/store.MANIFEST):
                store.recover(root)
                if final.exists():
                    prior = store.existing(root,pkg,final,source_hash)
                    prior_hash=prior['audio_sha256']
                    if opt.skip_existing and prior.get('verified_after_tag') and prior.get('requested')==requested:
                        return dict(prior,skipped=True)
        root.mkdir(parents=True,exist_ok=True)
        with RecycleDirectory(prefix='.movpkg-work-', dir=root) as td:
            job = Path(td)
            rec = _decrypt_one_track_impl(pkg,job,replace(opt,organize='off',skip_existing=False),album,
                                         log=log,max_frags=max_frags,cancel=cancel)
            if not rec.get('ok'):
                return rec
            if rec.get('tag_error'):
                raise ValueError(rec['tag_error'])
            tmp = Path(rec['out'])
            check_cancel(cancel)
            if opt.lyrics:
                lyrics_copy=job/'lyrics-copy.m4a'
                shutil.copyfile(tmp,lyrics_copy)
                try:
                    U.add_lyrics(lyrics_copy,opt.wrapper,rec.get('adam_id') or (rec.get('catalog') or {}).get('track_id'))
                    ok, detail=verify_audio(lyrics_copy,cancel)
                    if not ok:
                        raise ValueError(detail)
                except TaskCancelled:
                    raise
                except Exception as exc:
                    rec['lyrics_error']=str(exc)
                    log('歌词未写入，保留已校验的音频：'+str(exc))
                else:
                    tmp=lyrics_copy
            spec=audio_spec(tmp,cancel)
            actual=float(spec.get('duration') or 0)
            expected=float(rec.get('duration') or 0)
            if spec.get('codec_name')!='alac' or actual<=0:
                raise ValueError('最终音频规格或时长无效。')
            if max_frags is None and (rec.get('complete') is not True or expected<=0 or abs(expected-actual)>.15):
                raise ValueError(f'源包未完成或成品时长不符：源 {expected:.3f}s，成品 {actual:.3f}s。')
            ok,detail=verify_audio(tmp,cancel) if opt.verify else (None,'未请求最终复验')
            if opt.verify and ok is not True:
                raise ValueError('最终成品复验失败：'+detail)
            rec.update(verified_after_tag=ok,verified=ok,verify_detail=detail,actual_duration=actual,
                       out_quality=opt.out_quality,album_id=album.get('album_id'),requested=requested)
            check_cancel(cancel)
            if max_frags is not None:
                sample=root/'_samples'/(final.stem+'-'+uuid4().hex[:10]+'.m4a')
                sample.parent.mkdir(parents=True,exist_ok=True)
                tmp.rename(sample)
                return dict(rec,sample=True,out=str(sample),duration=actual,out_bytes=sample.stat().st_size)
            final.parent.mkdir(parents=True,exist_ok=True)
            rec['dest_dir']=str(final.parent)
            return store.publish(root,pkg,final,tmp,rec,source_hash,expected_previous=prior_hash,cancel=cancel)
    except TaskCancelled:
        raise
    except Exception as exc:
        record['reason']=str(exc)
        return record


def _decrypt_one_track_impl(pkg: Path, out_dir: Path, opt: Options,
                      album: dict | None = None, *, log=print,
                      max_frags: int | None = None, cancel=None) -> dict:
    pkg = Path(pkg)
    album = album or {}
    tracks: dict = album.get('tracks') or {}
    common: dict = album.get('common') or {}
    cover: bytes | None = album.get('cover')

    rec: dict = {'name': pkg.name, 'path': str(pkg), 'ok': False}
    meta = MP.guess_metadata(pkg)
    # 包内的 iTunes trackId 能给出**权威的碟号/轨号/曲名**，比解析文件名可靠得多
    # （文件名可能被截断、符号被替换、轨号缺失）。元数据匹配失败时这一步尤其重要。
    try:
        import catalog_id as _CID
        _got = _CID.resolve_package(pkg)
        if _got and _got.get('track'):
            meta['disc'] = _got.get('disc') or meta.get('disc')
            meta['track'] = _got.get('track') or meta.get('track')
            if _got.get('title'):
                meta['title'] = _got['title']
            rec['catalog'] = {'track_id': _got.get('track_id'),
                              'collection_id': _got.get('collection_id'),
                              'disc': _got.get('disc'), 'track': _got.get('track')}
    except Exception as e:
        rec['catalog_error'] = f'{type(e).__name__}: {e}'
    rec['meta_guess'] = {k: (str(v) if k == 'cover' else v) for k, v in meta.items()}

    dest_dir = Path(out_dir)
    if getattr(opt, 'organize', 'album') not in ('off', False, None, ''):
        dest_dir = album_dest_dir(out_dir, album, meta, opt.organize)
        rec['dest_dir'] = str(dest_dir)
    out = dest_dir / (pkg.stem + '.m4a')



    from catalog_id import extract_track_ids
    ids = extract_track_ids(pkg)
    if len(ids)>1:
        raise ValueError('源包含多个曲目 ID，无法唯一对应。')
    known=(rec.get('catalog') or {}).get('track_id')
    if ids and known and str(known)!=str(ids[0]):
        raise ValueError('目录识别结果与源曲目 ID 冲突。')
    if ids:
        rec.setdefault('catalog',{'track_id':ids[0]})
    chosen=tracks.get((meta.get('disc') or 1,meta.get('track')), {})
    matched_id=ids[0] if ids else known
    if matched_id and chosen.get('trackId') and str(chosen['trackId'])!=str(matched_id):
        raise ValueError('所选专辑位置属于另一首歌曲。')
    adam = str(ids[0]) if ids else opt.adam_id.strip() or None
    if not adam and meta.get('disc') and meta.get('track'):
        m = tracks.get((meta['disc'], meta['track']))
        if m and m.get('trackId'):
            adam = str(m['trackId'])
    rec['adam_id'] = adam

    check_cancel(cancel)
    prepared = None
    if pkg.suffix.casefold() == '.m4p':
        import m4p_source
        from dataclasses import replace
        try:
            status = wrapper_status(opt.wrapper,timeout=4) if opt.wrapper else {}
            if not status.get('ready'):
                raise ValueError(status.get('error') or 'M4P 需要可提供账号地区的已授权服务。')
            prepared = m4p_source.prepare(pkg, opt, cancel=cancel, log=log)
        except TaskCancelled:
            raise
        except Exception as exc:
            rec.update(reason=str(exc), processing_mode='apple_catalog_reacquire')
            return rec
        rec.update(prepared.stats)
        rec.setdefault('catalog', {'track_id': prepared.stats['source_catalog_id']})
        opt = replace(opt, key_uri=prepared.key_uri)
        adam = str(prepared.stats['source_catalog_id'])
        rec['adam_id'] = adam
    if pkg.suffix.casefold()=='.movpkg' and is_clear_package(pkg):
        class ClearAudio:
            def decrypt_many(self,samples):
                return samples
            def close(self):
                pass
        sources = [('未加密音轨', ClearAudio)]
    else:
        sources = resolve_key_sources(opt, pkg, adam, log=log)
    for desc, factory in sources:
        check_cancel(cancel)
        log(f'    [key] 尝试: {desc}')
        try:
            dec = factory()
        except TaskCancelled:raise
        except Exception as e:
            log(f'         取密钥失败: {e}')
            continue
        try:
            st = build_output(pkg, dec, out, max_frags=max_frags, log=log, cancel=cancel, prepared=prepared)
        except TaskCancelled:
            raise
        except Exception as e:
            log(f'         解密/封装失败: {type(e).__name__}: {e}')
            continue
        rec.update(st)
        rec['key_source'] = desc
        v, detail = verify_audio(out, cancel=cancel)
        rec['verified'] = v
        rec['verify_detail'] = detail
        rec['ffprobe'] = probe_media(out,cancel)
        log(f'    容器: {rec["ffprobe"]}')
        if v is not True:
            log(f'    校验失败: {detail}')
            try:
                recycle_path(out)
            except OSError:
                pass
            continue
        if prepared is not None:
            actual = audio_spec(out,cancel)
            rec['acquired_audio'] = actual
            if (actual.get('codec_name') != prepared.stats['source_codec']
                    or int(actual.get('channels') or 0) != 2
                    or max_frags is None and abs(float(actual.get('duration') or 0) - prepared.stats['duration']) > 2):
                recycle_path(out)
                rec.update(ok=False, reason='Apple 音源实际编码、声道或完整时长不匹配')
                return rec
        log('    校验: [OK] ffmpeg 解码无错误')
        # ---- 输出音质（位深 / 采样率）----
        # 必须在写标签之前做：ffmpeg 重编码会丢弃已有标签，转码成功后再交给 write_tags。
        # auto/auto 时 transcode_quality 直接返回，零开销。
        conv = transcode_quality(out, out.with_name(out.stem + '.quality' + out.suffix),
                                 getattr(opt, 'out_quality', '16/48000'),
                                 log=log, cancel=cancel)
        if conv.get('error'):
            log(f'    音质转换失败: {conv["error"]}')
            rec.update(ok=False, reason='音质转换失败: ' + str(conv['error']))
            try:
                recycle_path(out)
            except Exception:
                pass
            return rec
        if conv.get('converted'):
            import os as _os
            replace_output(out.with_name(out.stem + '.quality' + out.suffix), out)
            rec['quality'] = {'source': conv.get('src'), 'target': conv.get('target')}
            rec['ffprobe'] = probe_media(out,cancel)
            # 文件已被替换，体积必须重新统计（否则汇总里显示的是转码前的大小）
            rec['out_bytes'] = out.stat().st_size
            if 'stats' in rec and isinstance(rec['stats'], dict):
                rec['stats']['out_bytes'] = rec['out_bytes']
            log(f'    转码后容器: {rec["ffprobe"]}')
        # 元数据 + 封面
        m = None
        if tracks and meta.get('disc') and meta.get('track'):
            m = tracks.get((meta['disc'], meta['track']))
        if m:
            mm = dict(m)
            mm['copyright'] = common.get('copyright') or mm.get('copyright')
            # 统一专辑名来源：文件夹名是用 common['album'] 生成的，
            # 标签也必须用同一个字符串，否则会出现「目录叫 Aimai Elegy、标签写 愛迷エレジー+」
            # 这种不一致（Apple 的 collection 条目与 track 条目的本地化名可能不同）。
            if common.get('album'):
                mm['album'] = common['album']
            if common.get('album_artist'):
                mm['album_artist'] = common['album_artist']
            elif common.get('artist'):
                mm['album_artist'] = common['artist']
        else:
            # 回退：专辑元数据没匹配上时，至少用「文件名 + 目录名」写基本标签，
            # 否则批量解密时会出现"音频是对的但一个标签都没有"。
            mm = {
                'title': meta.get('title') or pkg.stem,
                'album': common.get('album') or meta.get('album') or '',
                'album_artist': (common.get('album_artist') or meta.get('artist') or ''),
                'artist': (common.get('artist') or common.get('album_artist')
                           or meta.get('artist') or ''),
                'track': meta.get('track'), 'disc': meta.get('disc'),
                'copyright': common.get('copyright'),
            }
            mm = {k: v for k, v in mm.items() if v not in (None, '')}
            if mm:
                rec['tag_fallback'] = True
        if mm:
            try:
                write_tags(out, mm, cover)
                rec['tagged'] = True
                rec['cover_embedded'] = bool(cover)
                log(f'    元数据: {mm.get("title")} / {mm.get("artist")}'
                    + ('  + 封面' if cover else '')
                    + ('  [回退自文件名/目录名]' if rec.get('tag_fallback') else ''))
            except Exception as e:
                rec['tag_error'] = str(e)
                log(f'    元数据写入失败: {e}')
        else:
            rec['tagged'] = False
        rec['ok'] = True
        return rec

    rec['reason'] = '所有密钥源都未通过解码校验'
    return rec


# ===========================================================================
# 自检
# ===========================================================================

def selftest(pkg: Path | None = None, log=print) -> dict:
    """不依赖 Apple 账号的自检：依赖、加密往返、样本铺设一致性。"""
    res: dict = {'checks': []}

    def chk(name, ok, detail=''):
        res['checks'].append({'name': name, 'ok': bool(ok), 'detail': str(detail)})
        log(f'  [{"√" if ok else "×"}] {name}' + (f' — {detail}' if detail else ''))
        return ok

    # 1) 依赖
    try:
        import temari
        chk('temari 可导入', True, f'版本 {getattr(temari, "__version__", "?")}')
    except Exception as e:
        chk('temari 可导入', False, e)
    try:
        import mutagen
        chk('mutagen 可导入', True, getattr(mutagen, 'version_string', ''))
    except Exception as e:
        chk('mutagen 可导入', False, e)
    try:
        from Crypto.Cipher import AES  # noqa
        chk('pycryptodome 可导入', True, 'cbcs/cenc 回退可用')
    except Exception as e:
        chk('pycryptodome 可导入', False, e)
    chk('ffmpeg 存在', FFMPEG.exists(), str(FFMPEG))
    chk('ffprobe 存在', FFPROBE.exists(), str(FFPROBE))

    # 2) 预共享模板
    if DEFAULT_TEMPLATE.exists():
        try:
            dec = MP.TemariDecryptor(DEFAULT_TEMPLATE.read_text(encoding='utf-8'))
            dec.close()
            chk('预共享模板可加载', True, f'{DEFAULT_TEMPLATE.stat().st_size} bytes')
        except Exception as e:
            chk('预共享模板可加载', False, e)
    else:
        chk('预共享模板可加载', False, '文件缺失')

    if pkg is None:
        return res

    if Path(pkg).suffix.casefold() == '.m4p':
        from m4p_source import probe
        info = probe(pkg)
        chk('M4P 结构及唯一歌曲 ID', info.get('ok'), info.get('error') or info.get('catalog_id'))
        chk('M4P 时长可读取', info.get('duration', 0) > 0,
            '联网获取同曲后再验证实际音源；本地检查不会修改文件')
        return res

    # 3) 结构
    try:
        info = probe_package(Path(pkg))
        chk('包结构可解析', info.get('ok', False), info.get('error', ''))
        chk('样本恰好铺满 mdat', info.get('tiling_ok'), 
            f"{info.get('fragments')} 分片 / {info.get('samples')} 样本")
        exp = info.get('expected_duration')
        if exp:
            diff = abs(exp - info.get('duration', 0))
            chk('样本数×帧长 与 分段时长一致', diff < 0.5,
                f'推算 {exp:.3f}s vs 实际 {info.get("duration"):.3f}s')
    except Exception as e:
        chk('包结构可解析', False, e)
        return res

    # 4) cbcs 加解密往返（用真实样本，验证 cbcs 实现严格互逆）
    try:
        from Crypto.Cipher import AES
        p = MP.open_package(Path(pkg))
        st = p.audio_stream('alac')
        raw = MP.assemble_encrypted(p, st)
        init, pos = V3MP4.parse_init(raw)
        ti = init.tracks.get(1) or next(iter(init.tracks.values()))
        frag, _ = V3MP4.parse_next_fragment(raw, pos, 0)
        key = bytes(range(16))
        dec = MP.RawKeyDecryptor(key, scheme='cbcs', crypt_bb=ti.crypt_byte_block,
                                 skip_bb=ti.skip_byte_block, constant_iv=ti.constant_iv)
        n_ok = 0
        n = min(8, len(frag.samples))
        for s in frag.samples[:n]:
            cipher = frag.mdat_payload[s.offset:s.offset + s.length]
            plain = dec.decrypt_sample(cipher, s.iv)
            back = dec.encrypt_sample(plain, s.iv)
            if back == cipher:
                n_ok += 1
        chk('cbcs 加解密严格互逆（真实样本）', n_ok == n, f'{n_ok}/{n} 个样本往返一致')
    except Exception as e:
        chk('cbcs 加解密严格互逆（真实样本）', False, e)
    return res


# ===========================================================================
# CLI
# ===========================================================================

def _print(*a, **k):
    print(*a, **k, flush=True)


def port_listeners(port: int = 12340) -> set[int]:
    """返回正在 LISTEN 指定端口的进程 PID（不依赖 psutil）。"""
    pids: set[int] = set()
    try:
        out = subprocess.run(['netstat', '-ano', '-p', 'tcp'],
                             capture_output=True, text=True,
                             encoding='utf-8', errors='replace', timeout=15).stdout or ''
    except Exception:
        return pids
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == 'TCP' \
                and parts[1].endswith(f':{port}') and parts[3].upper() == 'LISTENING':
            try:
                pids.add(int(parts[4]))
            except ValueError:
                pass
    return pids


def stop_owned_process(proc, log=None, *, job=None):
    from process_owner import stop_tree
    stop_tree(proc, job)


def wait_port_free(port: int = 12340, timeout: float = 20.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not port_listeners(port):
            return True
        time.sleep(0.5)
    return not port_listeners(port)


def find_wrapper_exe(wrapper_dir) -> Path | None:
    text = str(wrapper_dir or '').strip()
    if not text:
        return None
    d = Path(text)
    for n in ('wrapper-lite-qemu.exe', 'wrapper-lite-rootless', 'wrapper-lite'):
        p = d / n
        if p.is_file():
            return p.resolve()
    return None


# --- 登录输出自动诊断 ----------------------------------------------------
# 依据 Apple 认证服务 / lite 常见返回做归类，便于快速定位"为什么没收到验证码"
LOGIN_HINTS: list[tuple[str, str]] = [
    (r'(?i)incorrect|wrong password|invalid password|401|-20101|bad credentials',
     '**密码错误** —— Apple 在密码校验阶段就拒绝了，压根不会推送验证码。请核对密码（注意大小写/输入法）。'),
    (r'(?i)2fa|two-factor|verification code|verifycode|requiresHSA2',
     '已经走到 2FA 阶段：Apple 应该已推送验证码/授权提示，请检查所有受信任设备与受信任电话号码。'),
    (r'(?i)not been used with the (iTunes|App) Store|storefront|country|region',
     '账号未在该地区的商店开通（storefront 问题）。可在 iPhone 上用该账号打开一次 App Store / Apple Music 完成开通。'),
    (r'(?i)too many|rate limit|try again later|locked|disabled',
     '登录尝试过多/账号被临时限制。等一段时间再试。'),
    (r'(?i)app-specific password|app specific|two-step',
     '账号可能启用了"两步验证(旧机制)"或要求 App 专用密码，本工具用的 Apple Music 客户端登录方式不适用。'),
    (r'(?i)managed|child|family|age',
     '可能是儿童/受管理的家庭账号，需要家长账号授权。'),
    (r'(?i)ssl|certificate|tls|handshake',
     'TLS/证书问题（可能是中间人代理或网络干扰）。'),
    (r'(?i)timeout|timed out|connection refused|unreachable|resolve|dns',
     '网络层问题（超时/DNS/连接被拒）。'),
    (r'(?i)proxy',
     '代理相关错误。QEMU guest 不继承 Windows 系统代理，如需代理要显式传 --proxy。'),
    (r'(?i)failed to open 2fa\.txt|code-from-file',
     '命中了 --code-from-file 分支（读 guest 内 /data/2fa.txt），本机不该走这条路。'),
    (r'(?i)success|logged in|token (saved|cached)|cache.*token',
     '看起来登录成功。'),
]


def classify_login_output(text: str) -> list[str]:
    hits = []
    for pat, hint in LOGIN_HINTS:
        if re.search(pat, text):
            hits.append(hint)
    return hits


def cmd_login(args) -> int:
    import getpass
    from datetime import datetime
    opt = _opts_from_args(args)
    wdir = (args.wrapper_dir or opt.wrapper_dir or '').strip()
    exe = find_wrapper_exe(wdir)
    if not exe:
        _print(f'找不到 wrapper 启动器（目录: {wdir}）。用 --wrapper-dir 指定。')
        return 1
    _print(f'wrapper: {exe}')

    if args.probe_only:
        qemu = exe.parent / 'qemu' / 'bin' / 'qemu-system-x86_64.exe'
        if not qemu.is_file():
            _print('已找到启动器，缺少配套的 QEMU 运行时。')
            return 2
        result = run_media([str(qemu), '--version'], timeout=8)
        if result.returncode or 'QEMU' not in result.stdout:
            _print('QEMU 版本检查失败，返回码 '+str(result.returncode))
            return 2
        _print(result.stdout.splitlines()[0])
        _print('启动器和 QEMU 运行时检查通过。服务状态请使用 service-status。')
        return 0

    user = (args.user or os.environ.get('AM_APPLEID') or '').strip() or input('Apple ID: ').strip()
    pwd = args.password or os.environ.get('AM_PASSWORD') or getpass.getpass('密码（不回显）: ')

    extra: list[str] = []
    if getattr(args, 'log_level', None):
        extra += ['--log-level', args.log_level]
    if getattr(args, 'proxy', None):
        extra += ['--proxy', args.proxy]

    _print('\n注意：接下来会发起登录请求，Apple 才会把验证码推送到你的设备。')
    _print('      提示出现后请在 60 秒内提供验证码。')
    if extra:
        _print(f'      附加参数: {" ".join(extra)}')
    _print()

    # 验证码来源：交互输入 / 指定文件轮询（供自动化使用，60 秒窗口内）
    code_file = args.twofa_file or os.environ.get('AM_2FA_FILE') or None

    def ask_2fa():
        if code_file:
            cf = Path(code_file)
            _print(f'>>> 等待验证码写入文件: {cf}')
            _print('    Apple 的推送可能延迟几分钟；guest 的提示不会超时，这里最多等 15 分钟。')
            for i in range(1800):                      # 最多等 15 分钟
                try:
                    if cf.exists():
                        c = cf.read_text(encoding='utf-8', errors='replace').strip()
                        if c:
                            recycle_path(cf)
                            _print(f'>>> 已从文件读到验证码（{len(c)} 位）')
                            return c
                except Exception:
                    pass
                if i and i % 120 == 0:
                    _print(f'    …仍在等待（已 {i//120} 分钟）')
                time.sleep(0.5)
            _print('! 文件等待超时（15 分钟）。')
            return None
        _print('>>> 请输入 2FA 验证码（推送可能延迟几分钟，请耐心等；此处不限时）')
        try:
            return input('2FA 验证码: ').strip()
        except EOFError:
            return None

    r = wrapper_login(exe, user, pwd, on_2fa_needed=ask_2fa, on_log=_print,
                      extra_args=extra or None)

    # 把完整记录落盘，便于事后定位
    logdir = state_root() / 'logs'
    logdir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d-%H%M%S')
    logfile = logdir / f'login-{ts}.log'
    try:
        logfile.write_text(
            f'# wrapper: {exe}\n# account: {user}\n# args: {" ".join(extra) or "(无)"}\n'
            f'# returncode: {r["returncode"]}  2FA提示: {r["twofa_prompted"]}  '
            f'已送验证码: {r["code_sent"]}\n' + '-' * 70 + '\n' + r['output'] + '\n',
            encoding='utf-8')
    except Exception as e:
        _print(f'! 写日志失败: {e}')

    _print('\n' + '=' * 66)
    _print('诊断结果：')
    hints = classify_login_output(r['output'])
    if hints:
        for h in hints:
            _print('  · ' + h)
    else:
        _print('  · 输出里没有可识别的关键字（见下方原始输出）')
    if not r['twofa_prompted']:
        _print('  · 注意：**没有出现 2FA 提示** —— 说明登录没走到需要验证码的那一步，')
        _print('    所以 Apple 不会推送验证码。最常见原因是密码错误。')
    _print(f'\n完整记录: {logfile}')
    _print(f'原始输出行数: {len(r["output"].splitlines())}')
    return 0 if r['ok'] else 2


def cmd_probe(args) -> int:
    pkgs = collect_packages(args.target)
    if not pkgs:
        _print('没找到 .movpkg 或 .m4p')
        return 1
    _print(f'找到 {len(pkgs)} 个 .movpkg / .m4p\n')
    failed=False
    for p in pkgs:
        info = probe_package(p)
        if not info.get('ok'):
            failed=True
            _print(f'{p.name}\n    !! {info.get("error")}')
            continue
        _print(p.name)
        if info.get('complete') is False or info.get('tiling_ok') is False:
            failed=True
        if info.get('source_type') == 'm4p':
            _print(f'    Apple 歌曲 ID={info["catalog_id"]}，本地时长={info["duration"]:.2f}s')
            _print('    ' + info['status_hint'] + '；实际音源规格在联网获取后确认')
            continue
        _print(f'    选中 {info["stream"]} ({info["kind"]}, Complete={info["complete"]})  '
               f'分段={info["segments"]} 分片={info["fragments"]} 样本={info["samples"]}')
        _print(f'    时长={info["duration"]:.2f}s 加密体积={info["encrypted_bytes"]/1048576:.2f}MB  '
               f'样本铺设={"OK" if info["tiling_ok"] else "异常"}')
        _print(f'    原始编码={info["codec"]} 方案={info["scheme"]} '
               f'IV/样本={info["iv_size"]}B crypt:skip={info["crypt_bb"]}:{info["skip_bb"]}')
        _print(f'    {spec_text(info)}')
        for u in info['key_uris']:
            _print(f'    key: {u}' + ('   <- 预共享' if u == PREFETCH_KEY else ''))
        _print(f'    生效 key = {info["key_uri_used"]}')
    return 2 if failed else 0


def check_sample(packages,opt,*,log=print,cancel=None,fragments=2):
    import ui_support as U
    from dataclasses import replace
    state_root().mkdir(parents=True,exist_ok=True)
    with RecycleDirectory(prefix='probe-',dir=state_root()) as work:
        options=replace(opt,lyrics=False,cover=False,organize='off',frags=fragments)
        results=[]
        for pkg in packages:
            check_cancel(cancel)
            _,albums=U.preview([pkg],work,options,cancel=cancel,log=log)
            row=decrypt_one_track(pkg,work,options,albums[pkg.parent],max_frags=fragments,log=log,cancel=cancel)
            log(pkg.name+' '+('通过' if row.get('ok') else row.get('reason','未通过')))
            results.append(row)
        return results


def cmd_testkey(args) -> int:
    pkgs = collect_packages(args.target)
    if not pkgs:
        _print('没找到 .movpkg')
        return 1
    opt = _opts_from_args(args)
    selected=pkgs[:max(1,args.limit)]
    rows=check_sample(selected,opt,fragments=args.frags or 1,log=_print)
    return 0 if all(r.get('ok') for r in rows) else 3


def _opts_from_args(args) -> Options:
    opt = Options.load()
    for k in ('wrapper', 'wrapper_dir', 'wrapper_accel', 'album_id', 'country', 'key_hex',
              'key_uri', 'adam_id', 'cover_size', 'jobs', 'album_map'):
        v = getattr(args, k, None)
        if v not in (None, ''):
            setattr(opt, k, v)
    if getattr(args, 'no_cover', False):
        opt.cover = False
    if getattr(args, 'no_verify', False):
        opt.verify = False
    if getattr(args, 'auto_album', None) is not None:
        opt.auto_album = args.auto_album
    if getattr(args, 'skip_existing', False):
        opt.skip_existing = True
    if getattr(args, 'organize', None):
        opt.organize = args.organize
    for field_name in ('lyrics', 'prefer_local_cover', 'disc_subdirs'):
        if getattr(args, field_name, False):
            setattr(opt, field_name, True)
    if getattr(args, 'filename_format', None):
        opt.filename_format = args.filename_format
    if getattr(args, 'quality', None):
        opt.out_quality = str(args.quality)
    opt.force_album_id = bool(getattr(args, 'force_album_id', False))
    opt.frags = getattr(args, 'frags', None)
    if not 1 <= opt.jobs <= 8 or opt.frags is not None and opt.frags < 1:
        raise ValueError('并发数应为 1 至 8，分片上限须为正整数。')
    return opt


def cleanup_work_dirs(root):
    """Track workers recycle their own unique work directories on exit."""
    return 0


def cmd_decrypt(args) -> int:
    pkgs = collect_packages(args.target)
    if not pkgs:
        _print('没找到 .movpkg')
        return 1
    opt = _opts_from_args(args)
    out_dir = Path(args.out)
    import ui_support as U
    store.check_report(args.report,out_dir,pkgs)
    _,album_cache=U.preview(pkgs,out_dir,opt,log=_print)
    _print(f'\n开始解密 {len(pkgs)} 首 -> {out_dir}'
           + (f'  (并发 {opt.jobs})' if opt.jobs > 1 else ''))
    results: list[dict] = []
    if opt.jobs and opt.jobs > 1:
        from concurrent.futures import ThreadPoolExecutor
        lock = threading.Lock()

        def work(item):
            i, p = item
            with lock:
                _print(f'\n[{i}/{len(pkgs)}] {p.name}')
            r = decrypt_one_track(p, out_dir, opt, album_cache.get(Path(p).parent, {}),
                                  log=lambda *a: (_print(*a)), max_frags=opt.frags)
            with lock:
                _print(f'  -> {"OK" if r.get("ok") else "失败"} {p.name}')
            return r
        with ThreadPoolExecutor(max_workers=opt.jobs) as ex:
            results = list(ex.map(work, list(enumerate(pkgs, 1))))
    else:
        for i, p in enumerate(pkgs, 1):
            _print(f'\n[{i}/{len(pkgs)}] {p.name}')
            results.append(decrypt_one_track(p, out_dir, opt,
                                             album_cache.get(Path(p).parent, {}),
                                             log=_print, max_frags=opt.frags))

    ok = sum(1 for r in results if r.get('ok'))
    _print('\n' + '=' * 72)
    _print(f'完成: 成功 {ok} / 失败 {len(results) - ok} / 共 {len(results)}')
    for r in results:
        if r.get('ok'):
            _print(f'  [√] {r["name"]:<40} {r.get("out_bytes",0)/1048576:7.2f}MB  '
                   f'tags={"有" if r.get("tagged") else "无"}  '
                   f'cover={"有" if r.get("cover_embedded") else "无"}  '
                   f'key={r.get("key_source","")[:36]}')
        else:
            _print(f'  [×] {r["name"]:<40} {r.get("reason") or r.get("verify_detail","")}')
    store.batch_report(args.report,out_dir,results,'decrypt')
    return 0 if ok == len(results) else 2


def cmd_retag(args) -> int:
    """只重写标签/封面（音频已解密好的情况下用），不解密、不校验。

    用途：识别逻辑升级后，无需重新解密就能修正已有产物的元数据。
    """
    opt = _opts_from_args(args)
    root = Path(args.target)
    out_root = Path(args.out)
    files = collect_packages(root)
    if not files:
        _print('没有找到 .movpkg')
        return 1

    import ui_support as U
    store.check_report(getattr(args,'report',None),out_root,files)
    _,album_cache=U.preview(files,out_root,opt,log=_print)
    results = []
    for p in files:
        try:
            result = U.retag_one(p, out_root, opt, album_cache.get(p.parent, {}))
        except Exception as exc:
            result = dict(name=p.name, ok=False, reason=str(exc))
        results.append(result)
        _print(f'  [{"√" if result.get("ok") else "×"}] {p.name}: {result.get("reason", "音乐信息已更新")}')
    done = sum(bool(r.get('ok')) for r in results)
    _print(f'\n重写完成: 成功 {done} / 跳过 0 / 失败 {len(results)-done}')
    store.batch_report(getattr(args,'report',None),out_root,results,'retag')
    return 0 if done == len(results) else 2


def cmd_selftest(args) -> int:
    _print('自检：\n')
    pkgs = collect_packages(args.target) if getattr(args, 'target', None) else []
    res = selftest(pkgs[0] if pkgs else None, log=_print)
    bad = [c for c in res['checks'] if not c['ok']]
    _print(f'\n结果: {len(res["checks"]) - len(bad)}/{len(res["checks"])} 通过')
    return 0 if not bad else 1


def main() -> int:
    ap = argparse.ArgumentParser(description='Apple Music .movpkg -> 无 DRM ALAC')
    sub = ap.add_subparsers(dest='cmd')

    def common(sp, need_out=False):
        sp.add_argument('target', nargs='?')
        sp.add_argument('--wrapper', help='wrapper-lite 地址')
        sp.add_argument('--wrapper-dir', help='wrapper 程序目录（GUI 用）')
        sp.add_argument('--album-id', help='Apple Music 专辑 ID')
        sp.add_argument('--album-map', help='人工专辑映射 JSON 文件')
        sp.add_argument('--force-album-id', action='store_true', help='明确允许专辑曲目不匹配')
        sp.add_argument('--country', default=None)
        sp.add_argument('--no-auto-album', dest='auto_album', action='store_false', default=None)
        sp.add_argument('--key-hex')
        sp.add_argument('--key-uri')
        sp.add_argument('--adam-id')
        sp.add_argument('--frags', type=int)
        if need_out:
            sp.add_argument('-o', '--out', required=True)
            sp.add_argument('--cover-size', type=int)
            sp.add_argument('--lyrics', action='store_true')
            sp.add_argument('--prefer-local-cover', action='store_true')
            sp.add_argument('--disc-subdirs', action='store_true')
            sp.add_argument('--filename-format', choices=['source', 'disc_track_title'])
            sp.add_argument('--no-cover', action='store_true')
            sp.add_argument('--no-verify', action='store_true')
            sp.add_argument('--skip-existing', action='store_true')
            sp.add_argument('--jobs', type=int)
            sp.add_argument('--organize', choices=['off', 'album', 'artist_album'],
                            help='输出目录组织方式：off=直接放 -o；album=按专辑名建子文件夹（默认）；'
                                 'artist_album=按 专辑艺人/专辑 分层')
            sp.add_argument('--quality', choices=[v for _label, v in QUALITY_PRESETS],
                            help='输出音质档位（默认 16/48000）：源音质不高于该档位时不转换，'
                                 '高于时才转为该档位；auto=保持源规格')
            sp.add_argument('--report')

    health = sub.add_parser('service-status', help='检查后端连通性、业务状态和可用地区')
    health.add_argument('--wrapper', help='后端服务地址')
    health.add_argument('--timeout',type=float,default=4,help='单次 HTTP 等待秒数')
    health.set_defaults(func=cmd_service_status)
    p1 = sub.add_parser('probe'); common(p1); p1.set_defaults(func=cmd_probe)
    p2 = sub.add_parser('testkey'); common(p2)
    p2.add_argument('--limit', type=int, default=1); p2.set_defaults(func=cmd_testkey)
    p3 = sub.add_parser('decrypt'); common(p3, need_out=True); p3.set_defaults(func=cmd_decrypt)
    p4 = sub.add_parser('selftest'); common(p4); p4.set_defaults(func=cmd_selftest)
    p5 = sub.add_parser('retag'); common(p5, need_out=True); p5.set_defaults(func=cmd_retag)

    p5 = sub.add_parser('login', help='用两步式流程登录 Apple 账号（2FA 在请求发出后输入）')
    p5.add_argument('--wrapper-dir', help='wrapper 程序目录')
    p5.add_argument('--user', help='Apple ID（不给则交互输入）')
    p5.add_argument('--password', help='密码（不给则安全提示输入；不建议用此参数）')
    p5.add_argument('--proxy', help='给 wrapper 的代理，如 http://10.0.2.2:52345（guest 用 10.0.2.2 代表宿主机）')
    p5.add_argument('--log-level', default='debug', choices=['debug', 'info', 'warn', 'error'],
                    help='wrapper 日志级别（默认 debug，便于诊断）')
    p5.add_argument('--twofa-file', help='从该文件轮询验证码（自动化用；60 秒窗口内写入即可）')
    p5.add_argument('--probe-only', action='store_true',
                    help='只读检查启动器及 QEMU 版本')
    p5.set_defaults(func=cmd_login)

    args = ap.parse_args()
    if not getattr(args, 'func', None):
        ap.print_help()
        return 0
    try:
        return args.func(args)
    except TaskCancelled:
        _print('任务已停止，已完成的音频保留。')
        return 130
    except (ValueError, FileNotFoundError, OSError) as exc:
        _print('操作未完成：' + str(exc))
        return 2


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    raise SystemExit(main())
