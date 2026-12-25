# -*- coding: utf-8 -*-
"""Read the local Silver Palace (CN) HeSDK login session and fetch official Revelation Records.

Adapted from SilverPalaceGachaStats (MIT License, see THIRD_PARTY.md).
Only read-only operations are used:
  * local HeSDK key-value file (Wine Crypt32 DPAPI / Windows DPAPI) and launcher DeviceUDID
  * official HeSDK passport/authorize
  * official gacha redirect page and gacha/get_list pagination

Tokens/tickets stay in memory only and are never logged, persisted, or returned to the UI.
"""
from __future__ import annotations

import base64
import getpass
import glob
import hashlib
import json
import os
import re
import struct
import sys
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path

import requests
try:
    from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
except ImportError:  # pragma: no cover - cryptography < 43
    from cryptography.hazmat.primitives.ciphers.algorithms import TripleDES
from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SDK_BASE_URL = 'https://loginapi.leyuansu.com/v3/'
SDK_DC_APPID = 'silver_pccn_prod'
SDK_SERVER_PUB = (
    'MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEkd8yy112w3su3dipez5r14KmsZ1U7Yz4lWB6KOwQgbSg5i2'
    '/c6c1qwPaVvNngZq5TNw6itYAlIn7U5MrLcT5GQ=='
)
GACHA_HOST = 'pd-release-cn-gacha.happyelement.com.cn'
GACHA_SECRET = 'x8flJNZFMnUbEoJtueR2cyr0ytNEfs7h'
GACHA_LIST_PATH = '/server/index.php/gacha/get_list'
GACHA_REGION = 'cn'
GACHA_LANG = 'c_zh'
GACHA_TIME_OFFSET = '28800'

POOL_DEFS = {
    '2001': {'name': '限定角色'},
    '1001': {'name': '常驻角色'},
    '3001': {'name': '限定武器'},
    '1002': {'name': '常驻武器'},
    '4001': {'name': '首演角色'},
}

# 0 -> 3★, 1 -> 4★, 2 -> 4★ UP, 3 -> 5★, 4 -> 5★ UP
LEVEL_RARITY = {0: 3, 1: 4, 2: 4, 3: 5, 4: 5}
LEVEL_IS_UP = {0: False, 1: False, 2: True, 3: False, 4: True}

_WINE_DPAPI_MAGIC = b'Wine Crypt32 ok\x00'
_WINE_DPAPI_SECRET = b"I'm hunting wabbits"

_PAGE_INTERVAL_SEC = 0.3
_POOL_INTERVAL_SEC = 0.6
_BUSY_RETRY_DELAYS = (0.8, 1.5, 2.5, 4.0, 6.0)

_PROCESS_MARKERS = ('SilverPalaceClient-Win64-Shipping.exe', 'SilverPalaceClient.exe', 'SilverPalaceLauncherCN')
_LAUNCHER_REG_PATHS = (
    r'Software\Happyelements\SilverPalaceLauncherCN',
    r'Software\WOW6432Node\Happyelements\SilverPalaceLauncherCN',
)
OPEN_GAME_MESSAGE = '找不到游戏登录数据或启动器路径，请先打开游戏并登录一次。'


class SessionError(RuntimeError):
    """Raised when local login data is missing/invalid or the session has expired."""


class FetchCancelled(Exception):
    """Raised when the caller cancels an in-progress fetch via stop Event."""


@dataclass(repr=False)
class LocalSession:
    server_id: str
    role_id: str
    user_id: str
    channel_name: str
    channel_token: str
    hei_token: str
    game_version: str
    hotfix_version: str
    nickname: str = ''
    udid: str = ''
    game_root: str = ''
    wine_prefix: str = ''


def _sleep(seconds: float, stop=None) -> None:
    if stop is None:
        time.sleep(seconds)
        return
    if stop.wait(seconds):
        raise FetchCancelled


def _check_stop(stop) -> None:
    if stop is not None and stop.is_set():
        raise FetchCancelled


# --------------------------------------------------------------------------- Wine / Linux helpers

def _iter_lutris_yaml_paths() -> list[str]:
    paths: list[str] = []
    for base in (
        os.path.expanduser('~/.local/share/lutris/games'),
        os.path.expanduser('~/.var/app/net.lutris.Lutris/data/lutris/games'),
    ):
        if os.path.isdir(base):
            paths.extend(sorted(glob.glob(os.path.join(base, '*.yml'))))
    paths.sort(key=lambda p: (0 if 'silver' in os.path.basename(p).lower() or 'palace' in os.path.basename(p).lower() else 1, p))
    return paths


def _looks_like_wine_prefix(path: str) -> bool:
    return bool(path) and os.path.isdir(os.path.join(path, 'drive_c')) and (
        os.path.isfile(os.path.join(path, 'system.reg')) or os.path.isfile(os.path.join(path, 'user.reg'))
    )


def _dedupe_prefixes(candidates: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in candidates:
        if not raw:
            continue
        p = os.path.abspath(os.path.expanduser(raw))
        if not _looks_like_wine_prefix(p):
            continue
        real = os.path.realpath(p)
        if real not in seen:
            seen.add(real)
            out.append(p)
    return out


def _iter_wine_prefixes(extra_prefixes: tuple[str, ...] = ()) -> list[str]:
    candidates: list[str] = list(extra_prefixes)
    for env_key in ('SILVER_PALACE_WINEPREFIX', 'WINEPREFIX'):
        val = os.environ.get(env_key)
        if val:
            candidates.append(val)

    for yml in _iter_lutris_yaml_paths():
        try:
            with open(yml, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f:
                    m = re.match(r'^\s*prefix\s*:\s*(.+?)\s*$', line)
                    if m:
                        candidates.append(m.group(1).strip().strip("'\""))
        except OSError:
            continue

    candidates.extend([
        '~/.wine',
        *sorted(glob.glob(os.path.expanduser('~/Games/*'))),
        *sorted(glob.glob(os.path.expanduser('~/Games/*/pfx'))),
        *sorted(glob.glob(os.path.expanduser('~/.local/share/Steam/steamapps/compatdata/*/pfx'))),
        *sorted(glob.glob(os.path.expanduser('~/.local/share/bottles/bottles/*'))),
    ])
    return _dedupe_prefixes(candidates)


def _wine_path_to_host(prefix: str, win_path: str) -> str | None:
    s = win_path.strip().strip('"')
    m = re.match(r'^([A-Za-z]):[\\/](.*)$', s)
    if not m:
        return None
    drive = m.group(1).lower()
    rel = m.group(2).replace('\\', '/').lstrip('/')
    dos_link = os.path.join(prefix, 'dosdevices', f'{drive}:')
    base = None
    if os.path.islink(dos_link) or os.path.isdir(dos_link):
        base = os.path.realpath(dos_link)
    elif drive == 'c':
        base = os.path.join(prefix, 'drive_c')
    if not base:
        return None
    return os.path.normpath(os.path.join(base, rel))


def _unescape_wine_reg_str(raw: str) -> str:
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        raw = raw[1:-1]
    out: list[str] = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == '\\' and i + 1 < len(raw):
            nxt = raw[i + 1]
            if nxt in ('\\', '"'):
                out.append(nxt)
                i += 2
                continue
            if nxt == 'n':
                out.append('\n')
                i += 2
                continue
            if nxt == 'r':
                out.append('\r')
                i += 2
                continue
            if nxt == 't':
                out.append('\t')
                i += 2
                continue
        out.append(ch)
        i += 1
    return ''.join(out)


def _iter_wine_reg_sections(reg_path: str):
    if not os.path.isfile(reg_path):
        return
    section: str | None = None
    entries: dict[str, str] = {}
    pending = ''
    with open(reg_path, 'r', encoding='utf-8', errors='ignore') as f:
        for raw_line in f:
            line = raw_line.rstrip('\r\n')
            if pending:
                line = pending + line.lstrip()
                pending = ''
            if line.endswith('\\') and not line.endswith('\\\\'):
                pending = line[:-1]
                continue
            if line.startswith('['):
                if section is not None:
                    yield section, entries
                end = line.rfind(']')
                sec = line[1:end] if end != -1 else line[1:]
                section = sec.replace('\\\\', '\\').lower()
                entries = {}
                continue
            if section is None or not line or line.startswith('#') or line.startswith(';'):
                continue
            m = re.match(r'^"((?:[^"\\]|\\.)*)"\s*=\s*(.*)$', line)
            if m:
                k = _unescape_wine_reg_str('"' + m.group(1) + '"').lower()
                entries[k] = m.group(2).strip()
    if section is not None:
        yield section, entries


def _read_wine_reg_value(reg_path: str, section_path: str, name: str) -> str | None:
    target_sec = section_path.replace('\\\\', '\\').lower()
    target_key = name.lower()
    for sec, entries in _iter_wine_reg_sections(reg_path):
        if sec == target_sec and target_key in entries:
            val = entries[target_key]
            if val.startswith('"'):
                return _unescape_wine_reg_str(val)
            return val
    return None


def _wine_candidate_usernames(extra_prefixes: tuple[str, ...] = ()) -> list[str]:
    names: list[str] = ['steamuser']
    for pfx in _iter_wine_prefixes(extra_prefixes):
        users_dir = os.path.join(pfx, 'drive_c', 'users')
        if os.path.isdir(users_dir):
            try:
                for entry in sorted(os.listdir(users_dir)):
                    if entry.lower() not in ('public', 'all users') and os.path.isdir(os.path.join(users_dir, entry)):
                        names.append(entry)
            except OSError:
                pass
    for val in (os.environ.get('WINEUSERNAME'), os.environ.get('USER'), getpass.getuser(), 'Administrator'):
        if val:
            names.append(val)
    seen: set[str] = set()
    out: list[str] = []
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _crypt_derive_key_3des(base_hash: bytes) -> bytes:
    buf1 = bytes(b ^ 0x36 for b in base_hash) + b'\x36' * (64 - len(base_hash))
    buf2 = bytes(b ^ 0x5C for b in base_hash) + b'\x5C' * (64 - len(base_hash))
    return (hashlib.sha1(buf1).digest() + hashlib.sha1(buf2).digest())[:24]


def _dpapi_unprotect_wine(data: bytes, extra_prefixes: tuple[str, ...] = ()) -> bytes:
    pos = 0

    def take_u32() -> int:
        nonlocal pos
        if pos + 4 > len(data):
            raise SessionError('Wine DPAPI 数据格式异常')
        val, = struct.unpack_from('<I', data, pos)
        pos += 4
        return val

    def take_bytes(n: int) -> bytes:
        nonlocal pos
        if n < 0 or pos + n > len(data):
            raise SessionError('Wine DPAPI 数据长度越界')
        chunk = data[pos:pos + n]
        pos += n
        return chunk

    count0 = take_u32()
    info0 = take_bytes(16)
    count1 = take_u32()
    _info1 = take_bytes(16)
    null0 = take_u32()
    _descr = take_bytes(take_u32())
    cipher_alg = take_u32()
    cipher_key_len = take_u32()
    _data0 = take_bytes(take_u32())
    null1 = take_u32()
    hash_alg = take_u32()
    _hash_len = take_u32()
    salt = take_bytes(take_u32())
    cipher_blob = take_bytes(take_u32())
    fingerprint = take_bytes(take_u32())

    if count0 != 1 or count1 != 1 or null0 != 0 or null1 != 0 or info0 != _WINE_DPAPI_MAGIC:
        raise SessionError('本地 .kv_mk.bin 不是 Wine Crypt32 DPAPI 格式，无法在 Linux 下直接解密')
    if cipher_alg != 0x6603 or cipher_key_len != 168 or hash_alg != 0x8004:
        raise SessionError('不支持的 Wine DPAPI 加密算法参数')

    for uname in _wine_candidate_usernames(extra_prefixes):
        for nul in (b'\x00', b''):
            base = hashlib.sha1(uname.encode('utf-8') + nul + _WINE_DPAPI_SECRET + salt).digest()
            key = _crypt_derive_key_3des(base)
            dec = Cipher(TripleDES(key), modes.CBC(b'\x00' * 8)).decryptor()
            padded = dec.update(cipher_blob) + dec.finalize()
            try:
                unp = padding.PKCS7(64).unpadder()
                pt = unp.update(padded) + unp.finalize()
            except ValueError:
                continue
            if hashlib.sha1(pt).digest() == fingerprint:
                return pt
    raise SessionError('Wine DPAPI 解密登录数据失败，请确认已通过 Wine/Proton 登录过游戏')


def _dpapi_unprotect(data: bytes, extra_prefixes: tuple[str, ...] = ()) -> bytes:
    if sys.platform != 'win32':
        return _dpapi_unprotect_wine(data, extra_prefixes)
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_uint8))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    in_blob = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8)))
    out_blob = DATA_BLOB()
    ok = crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob))
    if not ok:
        raise OSError('CryptUnprotectData failed')
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def find_device_udid(extra_prefixes: tuple[str, ...] = ()) -> tuple[str | None, str]:
    """Return (DeviceUDID, wine_prefix) written by SilverPalaceLauncherCN."""
    env_udid = os.environ.get('SILVER_PALACE_UDID')
    if env_udid:
        prefix = extra_prefixes[0] if extra_prefixes else ''
        return env_udid.strip(), prefix
    if sys.platform != 'win32':
        for pfx in _iter_wine_prefixes(extra_prefixes):
            for reg_name in ('system.reg', 'user.reg'):
                reg_path = os.path.join(pfx, reg_name)
                for path in _LAUNCHER_REG_PATHS:
                    v = _read_wine_reg_value(reg_path, path, 'DeviceUDID')
                    if v:
                        return v, pfx
        return None, ''
    import winreg
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for path in _LAUNCHER_REG_PATHS:
            try:
                key = winreg.OpenKey(hive, path)
                try:
                    value, _ = winreg.QueryValueEx(key, 'DeviceUDID')
                    if value:
                        return str(value), ''
                finally:
                    key.Close()
            except OSError:
                continue
    return None, ''


# --------------------------------------------------------------------------- game & process discovery

def _looks_like_game_root(path: str) -> bool:
    return os.path.isdir(os.path.join(path, 'Content', 'Paks')) and os.path.isdir(os.path.join(path, 'Saved'))


def _normalize_game_root(path: str) -> str | None:
    try:
        p = os.path.abspath(path.strip().strip('"'))
    except Exception:
        return None
    for cand in (p, os.path.join(p, 'SilverPalace'), os.path.join(p, 'Silver Palace', 'SilverPalace')):
        if _looks_like_game_root(cand):
            return cand
    if os.path.basename(p).lower() == 'paks':
        root = os.path.dirname(os.path.dirname(p))
        if _looks_like_game_root(root):
            return root
    parent = os.path.dirname(p)
    if _looks_like_game_root(parent):
        return parent
    if os.path.basename(p).lower() == 'win64' and os.path.basename(os.path.dirname(p)).lower() == 'binaries':
        root = os.path.dirname(os.path.dirname(p))
        if _looks_like_game_root(root):
            return root
    return None


def _extract_binding_roots(bind_path: str, prefix: str | None = None) -> list[str]:
    roots: list[str] = []
    if not os.path.isfile(bind_path):
        return roots
    try:
        with open(bind_path, 'r', encoding='utf-8', errors='ignore') as f:
            raw = f.read()
    except OSError:
        return roots
    for m in re.finditer(r'"([^"]*(?:SilverPalace|Silver Palace)[^"]*)"', raw):
        cand_raw = m.group(1).replace('\\\\', '\\')
        cand = _wine_path_to_host(prefix, cand_raw) if prefix else cand_raw.replace('\\', '/')
        if cand:
            r = _normalize_game_root(cand)
            if r:
                roots.append(r)
    return roots


def discover_from_processes(proc_root: str = '/proc') -> tuple[list[str], list[str]]:
    """Infer (game_roots, wine_prefixes) from running game or launcher processes.

    Only inspects executable path, cwd, WINEPREFIX and STEAM_COMPAT_DATA_PATH.
    Never logs or retains command-line flags.
    """
    roots: list[str] = []
    prefixes: list[str] = []
    if sys.platform == 'win32' or not os.path.isdir(proc_root):
        return roots, prefixes
    try:
        pids = [name for name in os.listdir(proc_root) if name.isdigit()]
    except OSError:
        return roots, prefixes
    for pid in sorted(pids):
        pdir = os.path.join(proc_root, pid)
        try:
            with open(os.path.join(pdir, 'cmdline'), 'rb') as f:
                raw_cmd = f.read()
        except OSError:
            continue
        argv = [part.decode('utf-8', 'ignore') for part in raw_cmd.split(b'\x00') if part]
        if not argv:
            continue
        exe_arg = argv[0]
        if not any(marker.lower() in exe_arg.lower() for marker in _PROCESS_MARKERS):
            continue
        proc_prefixes: list[str] = []
        try:
            with open(os.path.join(pdir, 'environ'), 'rb') as f:
                raw_env = f.read()
        except OSError:
            raw_env = b''
        for item in raw_env.split(b'\x00'):
            if b'=' not in item:
                continue
            k, v = item.split(b'=', 1)
            key = k.decode('utf-8', 'ignore')
            val = v.decode('utf-8', 'ignore')
            if key == 'WINEPREFIX' and val:
                proc_prefixes.append(val)
            elif key == 'STEAM_COMPAT_DATA_PATH' and val:
                proc_prefixes.append(os.path.join(val, 'pfx'))
                proc_prefixes.append(val)
        proc_prefixes = _dedupe_prefixes(proc_prefixes)
        for pfx in proc_prefixes:
            if pfx not in prefixes:
                prefixes.append(pfx)
        try:
            cwd = os.readlink(os.path.join(pdir, 'cwd'))
        except OSError:
            cwd = ''
        if cwd:
            root = _normalize_game_root(cwd)
            if root and root not in roots:
                roots.append(root)
        for pfx in proc_prefixes:
            host_exe = _wine_path_to_host(pfx, exe_arg)
            if host_exe:
                root = _normalize_game_root(os.path.dirname(host_exe))
                if root and root not in roots:
                    roots.append(root)
            for bind in sorted(glob.glob(os.path.join(pfx, 'drive_c/users/*/AppData/Roaming/SilverPalaceLauncherCN/game_install_binding.conf.dat'))):
                for root in _extract_binding_roots(bind, prefix=pfx):
                    if root not in roots:
                        roots.append(root)
    return roots, prefixes


def _find_game_roots_linux(extra_prefixes: tuple[str, ...] = ()) -> list[str]:
    roots: list[str] = []

    def push(cand: str | None) -> None:
        if cand and cand not in roots:
            roots.append(cand)

    for yml in _iter_lutris_yaml_paths():
        try:
            with open(yml, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f:
                    m = re.match(r'^\s*(?:exe|DLSSG_TARGET_DIR)\s*:\s*(.+?)\s*$', line)
                    if m:
                        push(_normalize_game_root(os.path.expanduser(m.group(1).strip().strip("'\""))))
        except OSError:
            continue

    for pfx in _iter_wine_prefixes(extra_prefixes):
        for bind in sorted(glob.glob(os.path.join(pfx, 'drive_c/users/*/AppData/Roaming/SilverPalaceLauncherCN/game_install_binding.conf.dat'))):
            for root in _extract_binding_roots(bind, prefix=pfx):
                push(root)
        for reg_name in ('system.reg', 'user.reg'):
            for sec, entries in _iter_wine_reg_sections(os.path.join(pfx, reg_name)):
                if '\\uninstall\\' not in sec:
                    continue
                disp = _unescape_wine_reg_str(entries.get('displayname', ''))
                if '白银之城' in disp or 'Silver Palace' in disp or sec.endswith('\\silverpalacelaunchercn'):
                    for key in ('installlocation', 'installpath'):
                        if key in entries:
                            host_p = _wine_path_to_host(pfx, _unescape_wine_reg_str(entries[key]))
                            push(_normalize_game_root(host_p) if host_p else None)
        for rel in (
            'drive_c/Program Files/SilverPalaceLauncherCN/Silver Palace/SilverPalace',
            'drive_c/downloads/SilverPalaceLauncherCN/Silver Palace/SilverPalace',
            'drive_c/SilverPalaceLauncherCN/Silver Palace/SilverPalace',
        ):
            cand = os.path.join(pfx, rel)
            if _looks_like_game_root(cand):
                push(cand)
    return roots


def _data_dir(game_root: str | None) -> str | None:
    if not game_root:
        return None
    for rel in ('Saved/HeSDK/Data', 'Saved/HeSDKGlobal/Data'):
        d = os.path.join(game_root, rel)
        if os.path.isfile(os.path.join(d, 'HeSDK')) and os.path.isfile(os.path.join(d, 'HeSDK.crc')):
            return d
    return None


def _load_path_cache(cache_path: Path | None) -> tuple[str, str]:
    if not cache_path or not cache_path.is_file():
        return '', ''
    try:
        data = json.loads(cache_path.read_text('utf-8'))
        root = data.get('game_root', '') if isinstance(data, dict) else ''
        prefix = data.get('wine_prefix', '') if isinstance(data, dict) else ''
        return (root if isinstance(root, str) else ''), (prefix if isinstance(prefix, str) else '')
    except (OSError, ValueError):
        return '', ''


def _save_path_cache(cache_path: Path | None, game_root: str, wine_prefix: str) -> None:
    if not cache_path or not game_root:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temp = cache_path.with_suffix('.saving')
        text = json.dumps({'game_root': game_root, 'wine_prefix': wine_prefix}, ensure_ascii=False)
        with open(temp, 'w', encoding='utf-8') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, cache_path)
    except OSError:
        pass


# --------------------------------------------------------------------------- HeSDK KV decoding

def _read_varint(data: bytes, pos: int):
    res = 0
    shift = 0
    while pos < len(data):
        b = data[pos]
        pos += 1
        res |= (b & 0x7F) << shift
        shift += 7
        if b < 0x80:
            return res, pos
    return res, pos


def read_he_kv(data_dir: str) -> dict[str, bytes]:
    kv_path = os.path.join(data_dir, 'HeSDK')
    with open(kv_path, 'rb') as f:
        kv = f.read()
    with open(os.path.join(data_dir, 'HeSDK.crc'), 'rb') as f:
        crc = f.read()
    if len(kv) < 8 or len(crc) < 8:
        return {}
    ver = struct.unpack_from('<I', crc, 4)[0]
    if ver >= 4:
        sz28 = struct.unpack_from('<I', crc, 28)[0]
        sz32 = struct.unpack_from('<I', crc, 32)[0]
        size = sz28 if 0 < sz28 and 4 + sz28 <= len(kv) else sz32
    else:
        size = struct.unpack_from('<I', kv, 0)[0]
    if not size:
        size = len(kv) - 4
    end = min(len(kv), 4 + size)
    pos = 4
    _, pos = _read_varint(kv, pos)
    items: dict[str, bytes] = {}
    while pos < end:
        kl, pos = _read_varint(kv, pos)
        if kl <= 0 or kl > 300 or pos + kl > end:
            break
        k = kv[pos:pos + kl].decode('utf-8', 'replace')
        pos += kl
        vl, pos = _read_varint(kv, pos)
        if vl < 0 or pos + vl > end:
            break
        items[k] = kv[pos:pos + vl]
        pos += vl
    return items


def _kv_string(val: bytes | None) -> str:
    if not val:
        return ''
    n, pos = _read_varint(val, 0)
    if n <= 0 or pos + n > len(val):
        return ''
    return val[pos:pos + n].decode('utf-8', 'replace')


def _decrypt_one_key(data_dir: str, val: bytes, extra_prefixes: tuple[str, ...] = ()) -> dict:
    mk_path = os.path.join(data_dir, '.kv_mk.bin')
    if not os.path.isfile(mk_path):
        raise SessionError(OPEN_GAME_MESSAGE)
    try:
        with open(mk_path, 'rb') as f:
            mk_raw = f.read()
        mk = _dpapi_unprotect(mk_raw, extra_prefixes)
        hexd = hashlib.sha256(mk).hexdigest()
        key = hexd[:24].encode('ascii')
        iv = hexd[24:40].encode('ascii')
        ct = base64.b64decode(_kv_string(val))
        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        pt = dec.update(ct) + dec.finalize()
        unp = padding.PKCS7(128).unpadder()
        raw = unp.update(pt) + unp.finalize()
        return json.loads(raw.decode('utf-8'))
    except SessionError:
        raise
    except Exception as exc:
        raise SessionError('读取本地登录态失败，请先打开游戏重新登录后再试。') from exc


def _load_from_root(root: str, extra_prefixes: tuple[str, ...] = ()) -> LocalSession:
    data_dir = _data_dir(root)
    if not data_dir:
        raise SessionError(OPEN_GAME_MESSAGE)
    try:
        items = read_he_kv(data_dir)
    except OSError as exc:
        raise SessionError(OPEN_GAME_MESSAGE) from exc
    if 'HeSDKAccount.HeSDKUserInfo_onekey' not in items:
        raise SessionError(OPEN_GAME_MESSAGE)
    user = _decrypt_one_key(data_dir, items['HeSDKAccount.HeSDKUserInfo_onekey'], extra_prefixes)
    channel_token = str(user.get('ChannelToken') or '')
    hei_token = str(user.get('HeiToken') or '')
    if not channel_token or not hei_token:
        raise SessionError('本地登录会话缺少令牌，请重新打开游戏登录。')
    udid, found_prefix = find_device_udid(extra_prefixes)
    if not udid:
        raise SessionError(OPEN_GAME_MESSAGE)
    server_id = _kv_string(items.get('HeSDKUserInfo.HeSDKGameServerId')) or str(user.get('ServerId') or '')
    role_id = _kv_string(items.get('HeSDKUserInfo.HeSDKGameRoleId'))
    user_id = _kv_string(items.get('HeSDKUserInfo.HeSDKGameUserId')) or str(user.get('SdkUid') or '')
    if not server_id or not role_id or not user_id:
        raise SessionError('本地登录数据缺少角色或区服信息，请进入游戏后再试。')
    return LocalSession(
        server_id=server_id,
        role_id=role_id,
        user_id=user_id,
        channel_name=str(user.get('ChannelName') or 'mobile'),
        channel_token=channel_token,
        hei_token=hei_token,
        game_version=_kv_string(items.get('HeSDKMetaInfo.LastVersion')) or '1.0.0.0',
        hotfix_version=_kv_string(items.get('HeSDKMetaInfo.LastGameHotfixVersion')) or '',
        nickname=str(user.get('Nickname') or ''),
        udid=udid,
        game_root=root,
        wine_prefix=found_prefix,
    )


def load_session(game_root: str | None = None, *, cache_path: Path | None = None) -> LocalSession:
    """Resolve and decrypt the local HeSDK session.

    Priority:
      1. explicit game_root argument
      2. cached (game_root, wine_prefix) in cache_path
      3. SILVER_PALACE_GAME env var
      4. running game/launcher processes (/proc)
      5. Lutris YAML / Wine / Steam compatdata / Bottles scan
    """
    cache_file = Path(cache_path) if cache_path else None
    if game_root:
        norm = _normalize_game_root(game_root)
        if not norm:
            raise SessionError(OPEN_GAME_MESSAGE)
        session = _load_from_root(norm)
        _save_path_cache(cache_file, session.game_root, session.wine_prefix)
        return session

    cached_root, cached_prefix = _load_path_cache(cache_file)
    if cached_root:
        norm_cached = _normalize_game_root(cached_root)
        extra = (cached_prefix,) if cached_prefix else ()
        if norm_cached:
            try:
                session = _load_from_root(norm_cached, extra)
                if session.wine_prefix != cached_prefix or session.game_root != cached_root:
                    _save_path_cache(cache_file, session.game_root, session.wine_prefix)
                return session
            except SessionError:
                pass

    last_error: SessionError | None = None
    env_game = os.environ.get('SILVER_PALACE_GAME')
    if env_game:
        norm_env = _normalize_game_root(env_game)
        if norm_env:
            try:
                session = _load_from_root(norm_env)
                _save_path_cache(cache_file, session.game_root, session.wine_prefix)
                return session
            except SessionError as exc:
                last_error = exc

    proc_roots, proc_prefixes = discover_from_processes()
    proc_extra = tuple(proc_prefixes)
    for root in proc_roots:
        try:
            session = _load_from_root(root, proc_extra)
            _save_path_cache(cache_file, session.game_root, session.wine_prefix)
            return session
        except SessionError as exc:
            last_error = exc

    if sys.platform != 'win32':
        for root in _find_game_roots_linux(proc_extra):
            if root in proc_roots:
                continue
            try:
                session = _load_from_root(root, proc_extra)
                _save_path_cache(cache_file, session.game_root, session.wine_prefix)
                return session
            except SessionError as exc:
                last_error = exc

    raise last_error or SessionError(OPEN_GAME_MESSAGE)


# --------------------------------------------------------------------------- official API calls

def _sdk_authorize(session: LocalSession) -> str:
    srv = serialization.load_der_public_key(base64.b64decode(SDK_SERVER_PUB))
    priv = ec.generate_private_key(ec.SECP256R1())
    shared = priv.exchange(ec.ECDH(), srv)
    h = hashes.Hash(hashes.SHA256())
    h.update(shared)
    sym = h.finalize()
    pub_b64 = base64.b64encode(priv.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()
    body = {
        'channelToken': session.channel_token,
        'heiToken': session.hei_token,
        'udid': session.udid,
        'channelName': session.channel_name or 'email',
    }
    nonce = os.urandom(12)
    ct = AESGCM(sym).encrypt(nonce, json.dumps(body, separators=(',', ':')).encode(), None)
    headers = {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'Lys-Service': 'app',
        'Lys-Client-Pub': pub_b64,
        'lys-request-base64encoded': 'true',
        'sdk-udid': session.udid,
        'sdk-appid': 'silver',
        'sdk-channelname': session.channel_name or 'mobile',
        'sdk-gameversion': session.game_version,
        'sdk-platform': 'windows',
        'Lys-TraceId': uuid.uuid4().hex,
        'Lys-DcAppId': SDK_DC_APPID,
        'Lys-SessionId': uuid.uuid4().hex.upper(),
        'Lys-PageSource': 'login',
    }
    try:
        r = requests.post(SDK_BASE_URL + 'api/v3/passport/authorize', headers=headers,
                          data=base64.b64encode(nonce + ct).decode(), timeout=20)
    except requests.RequestException as exc:
        raise SessionError('无法连接 HeSDK 登录服务，请检查网络。') from exc
    try:
        j = r.json()
    except Exception as exc:
        raise SessionError(f'HeSDK 返回异常（HTTP {r.status_code}）。') from exc
    if j.get('code') != 0:
        raise SessionError('登录态验证失败，请先打开游戏重新登录后再试。')
    try:
        raw = base64.b64decode(j['data'])
        data = json.loads(AESGCM(sym).decrypt(raw[:12], raw[12:], None))
    except Exception as exc:
        raise SessionError('无法解密 HeSDK 登录响应。') from exc
    ticket = str(data.get('ticket') or '')
    if not ticket:
        raise SessionError('HeSDK 未返回 ticket，请重新登录游戏后再试。')
    return ticket


def _get_pool_token(session: LocalSession, ticket: str, pool_id: str) -> str:
    ts = int(time.time())
    p = {
        'inapp': '1', 'lang': GACHA_LANG, 'packtype': 'release', 'pool_id': pool_id,
        'region': GACHA_REGION, 'role_id': session.role_id, 'ticket': ticket,
        'timeoffset': GACHA_TIME_OFFSET, 'timestamp': str(ts), 'udid': session.udid,
        'user_id': session.user_id, 'world_id': session.server_id,
    }
    formatted = '&'.join(f'{k}={urllib.parse.quote(str(v), safe="")}' for k, v in p.items())
    sign = hashlib.md5((formatted + GACHA_SECRET).encode()).hexdigest()
    url = f'https://{GACHA_HOST}/gacha/redirect?{formatted}&sign={sign}'
    try:
        r = requests.get(url, timeout=30)
    except requests.RequestException as exc:
        raise SessionError('无法连接破幕记录服务，请检查网络。') from exc
    if r.headers.get('content-type', '').startswith('application/json'):
        raise SessionError('破幕记录服务返回错误，请重新登录后再试。')
    m = re.search(r'GACHA_ACCESS_TOKEN\s*=\s*"([^"]*)"', r.text)
    if not m or not m.group(1):
        raise SessionError('获取破幕记录令牌失败，请在游戏内打开一次「破幕记录」后再试。')
    return m.group(1)


def _fetch_page(token: str, page: int, cursor: str = '', *, stop=None) -> dict:
    url = f'https://{GACHA_HOST}{GACHA_LIST_PATH}'
    for attempt in range(len(_BUSY_RETRY_DELAYS) + 1):
        _check_stop(stop)
        params = {'page': str(page), 'cursor': cursor, 't': str(int(time.time() * 1000))}
        try:
            r = requests.get(url, params=params, headers={'Authorization': 'Bearer ' + token}, timeout=30)
        except requests.RequestException as exc:
            raise SessionError('拉取破幕记录失败，请检查网络。') from exc
        if r.status_code in (429, 500, 502, 503, 504) and attempt < len(_BUSY_RETRY_DELAYS):
            _sleep(_BUSY_RETRY_DELAYS[attempt], stop)
            continue
        try:
            j = r.json()
        except Exception as exc:
            raise SessionError(f'破幕记录接口返回异常（HTTP {r.status_code}）。') from exc
        code = j.get('code')
        desc = str(j.get('desc') or '').lower()
        if code == 0:
            return j
        is_busy = code == -7429 or 'busy' in desc
        if is_busy and attempt < len(_BUSY_RETRY_DELAYS):
            _sleep(_BUSY_RETRY_DELAYS[attempt], stop)
            continue
        if is_busy:
            raise SessionError('破幕记录服务繁忙，请稍后重试。')
        raise SessionError('破幕记录读取失败，请稍后重试。')
    raise SessionError('破幕记录读取失败，请稍后重试。')


def fetch_pool(session: LocalSession, pool_id: str, *, on_page=None, stop=None) -> list[dict]:
    """Return all records of one pool, newest first."""
    _check_stop(stop)
    ticket = _sdk_authorize(session)
    _check_stop(stop)
    token = _get_pool_token(session, ticket, pool_id)
    rows: list[dict] = []
    seen: set[str] = set()
    page, cursor = 1, ''
    while True:
        _check_stop(stop)
        js = _fetch_page(token, page, cursor, stop=stop)
        d = js.get('data')
        if not isinstance(d, dict) or not isinstance(d.get('log_data'), list):
            raise SessionError('破幕记录分页格式异常。')
        got = d['log_data']
        for r in got:
            if not isinstance(r, dict) or str(r.get('level')) not in ('0', '1', '2', '3', '4'):
                raise SessionError('官方记录星级异常。')
            rows.append({
                'pool_id': str(pool_id),
                'item_name': str(r.get('item_name') or ''),
                'date': str(r.get('date') or ''),
                'level': int(r.get('level') or 0),
            })
        if on_page is not None:
            on_page(page, len(rows))
        nxt = d.get('next_cursor')
        if not got and (page > 1 or nxt not in (None, '', 0)):
            raise SessionError('破幕记录分页意外中断。')
        if nxt in (None, '', 0):
            break
        if str(nxt) in seen:
            raise SessionError('破幕记录分页游标重复。')
        seen.add(str(nxt))
        cursor = str(nxt)
        page += 1
        if page > 1000:
            raise SessionError('破幕记录页数异常。')
        _sleep(_PAGE_INTERVAL_SEC, stop)
    return rows
