#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
央视频 CCTV-4K / 8K / 16-4K 真 4K 直播本地代理

    python yangshipin4k.py              启动，默认 8080
    python yangshipin4k.py --port 8080

服务接口:
    /live.m3u8               全部频道

风控要点（APK 实证 + 实测）:
  1. 不是只调 app/start 就能拿流。TV 端启动时会依次上报并预热：
     collect(app_start_d1) -> dictionary -> app/start -> app 事件 -> page 事件
     -> cloud get/register -> device_info -> heartbeat -> index -> drm/version config，
     缺了这条行为链，live/v1/01 会直接返回 HTTP 400（这也解释了大量“裸请求”脚本过不了风控）。
  2. live/v1/02 的 body 是 {"guid": AES-GCM(session_key, "")}（空串密文）。
     实测同一设备传加密后的 cloud_guid 反而 400（边缘返回静态 {"result":"400"}），
     代码里保留空串失败后回退 cloud_guid 的双路。
  3. 风控是“按设备身份”记账的：一台设备换到一条链接后，再用它调 live/v1/01 会 400，
     而且被拒过的身份以后一直 400。本脚本固定使用同一台 TV 设备身份，不做重置/轮换，
     也不做任何主动等待/冷却，接口 4xx 直接报错交给调用方判断。不要部署在 VPS/机房 IP 上。
  4. X-Fingerprint = sha256(sha256(AK + X-Uid + ts_ms + 当日0点毫秒))，
     app/start 的 X-Timestamp 必须等于该 ts_ms；X-Fingerprint 前 32 位即
     app/start 响应 data.key 的 AES-256-GCM 密钥。
  5. X-Uid = SHA1(android_id | UUID(hash(build串), hash(model)))；UID 头是 android_id；
     CtvitHttp 的 JSON POST 不带 appcommon，表单类请求（VDN getstream）表单里带
     appcommon={adid:android_id, av, an, ap:"cctv_app_tv"}。
所有代码都在本文件内完成，AES-256-GCM 与 RSA-OAEP-SHA256 也由内置纯 Python
实现，只用标准库。分片改写为 /proxy.ts?ts=<base64url(JSON{u:url,h:签名头})>，
由本脚本带着签名头转发，播放器不需要发任何特殊请求头。
"""
import base64
import binascii
import dataclasses
import functools
import gzip
import hashlib
import os
import hmac
import http.cookiejar
import json
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AK = "9f5c54c4ed0e50109b800f7e28fec205"
RSA_PUBLIC_KEY = (
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAkKeLy4ywWLSnBkwRyqYgF3HMIj05V5uuh5HjyEsZOWnu1NHu3jPQv3sr32wwQNYv5qapsNXmNgLUDHtgHZxqPQAYXltjSRc0qhcD286t62wOIHId8zXS3s1Jy4rgU4qjQWzI9rp/1sE0pMsmwTaJa4zuJ5iz8VwF8Av5oJ1k+HxY+/HLnjNlW1hmWLpuDYmkZYuAoTHa1VGeHQh9FEKI8ZcL3GTQphShUoC+Kg3P1hGUVTtCYapmzPS5lkAdwebuzwvTCfGiTErYZCnPBUSeV7BVlgjtLYIi29KvF0a8FHsJMfe/UdHcyW/RihsIYOtDQcRRpFGXyPXbVrzFJse24QIDAQAB"
)
APP_NAME = "央视频电视投屏助手"
APP_TYPE = "cctv_app_tv"
REPORT_APP_KEY = "1178c84d-4818-44ff-b415-02106e87e144"
LIVE_USER_ID = "BAEBFF2B-C516-4F34-ABC0-A824A6461CBD"

CLOUD_REGISTER = "https://ytpcloudws.cctv.cn/cloudps/wssapi/device/v2/register"
APP_START = "https://ytpaddr.cctv.cn/gsnw/api/app/start/v1/01"
LIVE_V1_01 = "https://ytpaddr.cctv.cn/gsnw/api/live/v1/01"
LIVE_V1_02 = "https://ytpaddr.cctv.cn/gsnw/api/live/v1/02"
VDN_GETSTREAM = "https://ytpvdn.cctv.cn/cctvmobileinf/rest/cctv/videoliveUrl/getstream"
CLOUD_GET = "https://ytpcloudws.cctv.cn/cloudps/wssapi/device/v2/get"
DRM_CONFIG = "https://ytpaddr.cctv.cn/gsnw/drm/config/obtain/v1"
VERSION_CONFIG = "https://ytpaddr.cctv.cn/gsnw/version/config/obtain/v1"
DICTIONARY = "https://ytpaddr.cctv.cn/gsnw/player/dictionary/obtain/v1"
INDEX = "https://ytpaddr.cctv.cn/gsnw/api/index/v1/01"
REPORT_SINGLE = "https://ytpdata.cctv.cn/das/app/data/message/single"
COLLECT_REPORT = "https://collect.cctv.cn/cctvmobileinf/rest/cctv/receive/new/app"
COLLECT_SDK_VERSION = "1.0.0"
PAGE_NAME = "com.cctv.tv.mvp.ui.activity.MainActivity"
RESULT_OK = 0
RESULT_NEEDS_REGISTER = 601
RESULT_GET_INVALID = 2
RESULT_REGISTERED_ELSEWHERE = 694
RESULT_REGISTER_RETRY_LATER = 695

APP_CHANNEL = "CCTV"  # Manifest meta-data CCTV_TV_CHANNEL
VERSION = "1.4.2"     # yspdstpzs versionName
RATE = "36p"

# key: (live_id, 名称, 分组)
CHANNELS = {
    "cctv4k": ("Live1767871224782105", "CCTV-4K 超高清", "央视频 4K"),
    "cctv8k": ("Live1688400593818102", "CCTV-8K", "央视频 4K"),
    "cctv164k": ("Live1704966749996185", "CCTV-16 4K", "央视频 4K"),
}


# 场景：CCTV-4K/8K 真 4K 只在 TV 端高码率接口下发；固定使用这一个实测可用的 8K 电视型号，
# 屏参/型号/版本要与指纹串自洽。
TV = [
    {"brand": "Sony", "manufacturer": "Sony", "model": "XR-85Z9K", "report_model": "XR85Z9K", "hardware": "mt5895", "board": "mt5895", "version_id": "SONYTV.2022.XR_85Z9K", "screen_param": "7680-4320-280", "cast_model": "XR-85Z9K"},
]

MASK64 = (1 << 64) - 1


def now_ms():
    return int(time.time() * 1000)


def short_text(data, limit=300):
    if isinstance(data, (bytes, bytearray)):
        data = data.decode("utf-8", "replace")
    if not isinstance(data, str):
        data = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return data.replace("\r", " ").replace("\n", " ")[:limit]


def sha256_hex(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def md5_hex(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def java_hash(text):
    h = 0
    for ch in text:
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    return h - 0x100000000 if h & 0x80000000 else h


def random_mac():
    raw = bytearray(secrets.token_bytes(6))
    raw[0] = (raw[0] | 2) & 254
    return ":".join("%02x" % b for b in raw)


def slug(text):
    return "".join(ch.lower() if (ch.isascii() and ch.isalnum()) else "_" for ch in text)


def b64u_encode(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64u_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# AES-256-GCM（纯 Python）
def aes_key32(key_text):
    raw = key_text.encode("utf-8")[:32]
    return raw + b"\x00" * (32 - len(raw))


def _gf_mul(a, b):
    out = 0
    for _ in range(8):
        if b & 1:
            out ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return out


def _gf_inv(a):
    if a == 0:
        return 0
    result, base, exp = 1, a, 254
    while exp:
        if exp & 1:
            result = _gf_mul(result, base)
        base = _gf_mul(base, base)
        exp >>= 1
    return result


def _rotl8(x, n):
    return ((x << n) | (x >> (8 - n))) & 0xFF


def _build_sbox():
    table = []
    for i in range(256):
        x = _gf_inv(i)
        table.append(x ^ _rotl8(x, 1) ^ _rotl8(x, 2) ^ _rotl8(x, 3) ^ _rotl8(x, 4) ^ 0x63)
    return table


_SBOX = _build_sbox()


@functools.lru_cache(maxsize=8)
def _aes256_round_keys(key):
    if len(key) != 32:
        raise ValueError("AES-256 需要 32 字节密钥")
    words = [list(key[4 * i:4 * i + 4]) for i in range(8)]
    rcon = 1
    for i in range(8, 60):
        temp = list(words[i - 1])
        if i % 8 == 0:
            temp = [_SBOX[temp[(j + 1) % 4]] for j in range(4)]
            temp[0] ^= rcon
            rcon = _gf_mul(rcon, 2)
        elif i % 8 == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([words[i - 8][j] ^ temp[j] for j in range(4)])
    return tuple(bytes(b for w in words[4 * r:4 * r + 4] for b in w) for r in range(15))


def _mix_column(col):
    t = col[0] ^ col[1] ^ col[2] ^ col[3]
    return [
        col[0] ^ t ^ _gf_mul(col[0] ^ col[1], 2),
        col[1] ^ t ^ _gf_mul(col[1] ^ col[2], 2),
        col[2] ^ t ^ _gf_mul(col[2] ^ col[3], 2),
        col[3] ^ t ^ _gf_mul(col[3] ^ col[0], 2),
    ]


def _aes256_encrypt_block(key, block):
    round_keys = _aes256_round_keys(key)
    state = [block[i] ^ round_keys[0][i] for i in range(16)]
    for rnd in range(1, 15):
        state = [_SBOX[b] for b in state]
        shifted = [0] * 16
        for c in range(4):
            for r in range(4):
                shifted[4 * c + r] = state[4 * ((c + r) % 4) + r]
        state = shifted
        if rnd != 14:
            mixed = []
            for c in range(4):
                mixed.extend(_mix_column(state[4 * c:4 * c + 4]))
            state = mixed
        state = [state[i] ^ round_keys[rnd][i] for i in range(16)]
    return bytes(state)


_GCM_R = 0xE1 << 120  # GF(2^128) 约简多项式 x^128 + x^7 + x^2 + x + 1


def _gf128_mul(x, y):
    z = 0
    v = y
    for i in range(127, -1, -1):
        if (x >> i) & 1:
            z ^= v
        if v & 1:
            v = (v >> 1) ^ _GCM_R
        else:
            v >>= 1
    return z


def _ghash(h, data):
    y = 0
    for off in range(0, len(data), 16):
        block = data[off:off + 16].ljust(16, b"\x00")
        y = _gf128_mul(y ^ int.from_bytes(block, "big"), h)
    return y


def _pad16(data):
    rem = len(data) % 16
    return data if rem == 0 else data + b"\x00" * (16 - rem)


def _inc32(block):
    low = (int.from_bytes(block[12:], "big") + 1) & 0xFFFFFFFF
    return block[:12] + low.to_bytes(4, "big")


def _gctr(key, icb, data):
    out = bytearray()
    counter = int.from_bytes(icb, "big")
    for off in range(0, len(data), 16):
        stream = _aes256_encrypt_block(key, counter.to_bytes(16, "big"))
        chunk = data[off:off + 16]
        out.extend(a ^ b for a, b in zip(chunk, stream))
        counter = (counter & ~0xFFFFFFFF) | ((counter + 1) & 0xFFFFFFFF)
    return bytes(out)


def _aes256_gcm_tag(key, nonce, aad, cipher):
    h = int.from_bytes(_aes256_encrypt_block(key, b"\x00" * 16), "big")
    j0 = nonce + b"\x00\x00\x00\x01"
    lengths = (len(aad) * 8).to_bytes(8, "big") + (len(cipher) * 8).to_bytes(8, "big")
    s = _ghash(h, _pad16(aad) + _pad16(cipher) + lengths).to_bytes(16, "big")
    mask = _aes256_encrypt_block(key, j0)
    return bytes(a ^ b for a, b in zip(s, mask))


def _aes256_gcm_encrypt(key, nonce, plaintext, aad=b""):
    if len(nonce) != 12:
        raise ValueError("GCM nonce 必须为 12 字节")
    j0 = nonce + b"\x00\x00\x00\x01"
    cipher = _gctr(key, _inc32(j0), plaintext)
    return cipher + _aes256_gcm_tag(key, nonce, aad, cipher)


def _aes256_gcm_decrypt(key, nonce, data_with_tag, aad=b""):
    if len(nonce) != 12 or len(data_with_tag) < 16:
        raise ValueError("GCM 密文过短")
    cipher, tag = data_with_tag[:-16], data_with_tag[-16:]
    if not hmac.compare_digest(_aes256_gcm_tag(key, nonce, aad, cipher), tag):
        raise ValueError("GCM 认证标签校验失败")
    j0 = nonce + b"\x00\x00\x00\x01"
    return _gctr(key, _inc32(j0), cipher)


def gcm_decrypt_b64(payload, key_text):
    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RuntimeError("AES-GCM 载荷不是合法 base64: %s" % exc)
    if len(raw) <= 12:
        raise RuntimeError("AES-GCM 载荷过短")
    try:
        plain = _aes256_gcm_decrypt(aes_key32(key_text), raw[:12], raw[12:])
    except Exception as exc:
        raise RuntimeError("AES-GCM 解密失败: %s" % exc)
    return plain.decode("utf-8")


def gcm_encrypt_b64(plain_text, key_text):
    nonce = secrets.token_bytes(12)
    cipher = _aes256_gcm_encrypt(aes_key32(key_text), nonce, plain_text.encode("utf-8"))
    return base64.b64encode(nonce + cipher).decode("ascii")


# RSA-OAEP-SHA256（纯 Python）
def _mgf1_sha256(seed, length):
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hashlib.sha256(seed + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(out[:length])


def _read_der_tlv(data, pos):
    tag = data[pos]
    length = data[pos + 1]
    pos += 2
    if length & 0x80:
        nbytes = length & 0x7F
        length = int.from_bytes(data[pos:pos + nbytes], "big")
        pos += nbytes
    return tag, pos, pos + length


def _parse_rsa_public_key(der):
    tag, start, _end = _read_der_tlv(der, 0)
    if tag != 0x30:
        raise ValueError("SPKI 结构错误")
    _tag, _alg_start, alg_end = _read_der_tlv(der, start)
    tag, bits_start, bits_end = _read_der_tlv(der, alg_end)
    if tag != 0x03:
        raise ValueError("缺少公钥 BIT STRING")
    key_der = der[bits_start + 1:bits_end]
    tag, seq_start, _seq_end = _read_der_tlv(key_der, 0)
    if tag != 0x30:
        raise ValueError("RSAPublicKey 结构错误")
    _t1, n_start, n_end = _read_der_tlv(key_der, seq_start)
    _t2, e_start, e_end = _read_der_tlv(key_der, n_end)
    return int.from_bytes(key_der[n_start:n_end], "big"), int.from_bytes(key_der[e_start:e_end], "big")


def rsa_encrypt_device_id(device_id):
    try:
        n, e = _parse_rsa_public_key(base64.b64decode(RSA_PUBLIC_KEY, validate=True))
    except Exception as exc:
        raise RuntimeError("RSA 公钥解析失败: %s" % exc)
    k = (n.bit_length() + 7) // 8
    hlen = 32
    message = device_id.encode("utf-8")
    if len(message) > k - 2 * hlen - 2:
        raise RuntimeError("device_id 过长，超出 RSA-OAEP 单块上限")
    db = hashlib.sha256(b"").digest() + b"\x00" * (k - len(message) - 2 * hlen - 2) + b"\x01" + message
    seed = secrets.token_bytes(hlen)
    masked_db = bytes(a ^ b for a, b in zip(db, _mgf1_sha256(seed, k - hlen - 1)))
    masked_seed = bytes(a ^ b for a, b in zip(seed, _mgf1_sha256(masked_db, hlen)))
    m = int.from_bytes(b"\x00" + masked_seed + masked_db, "big")
    if m >= n:
        raise RuntimeError("RSA 编码块超出模数范围")
    return base64.b64encode(pow(m, e, n).to_bytes(k, "big")).decode("ascii")


# 设备身份与状态
def build_profile(android_id, mac, t=None):
    t = t or TV[0]
    brand_id = slug(t["brand"])
    device = "%s_%s" % (brand_id, slug(t["model"]))
    width, height = t["screen_param"].split("-")[:2]
    return {
        "android_id": android_id,
        "mac": mac,
        "hardware": t["hardware"],
        "board": t["board"],
        "brand": t["brand"],
        "device": device,
        "manufacturer": t["manufacturer"],
        "model": t["model"],
        "product": device,
        "tags": "release-keys",
        "build_type": "user",
        "user": "build",
        "resolution": "%s*%s" % (width, height),
        "display": "%s-user 13 %s 2024 release-keys" % (t["model"], t["version_id"]),
        "version_id": t["version_id"],
        "host": "%s-tv-build" % brand_id,
        "fingerprint": "%s/%s/%s:13/%s/2024:user/release-keys" % (
            t["manufacturer"], device, device, t["version_id"]),
        "report_model": t["report_model"],
    }


def compute_x_uid(profile):
    build_str = (
        "1698" + profile["hardware"] + profile["board"] + profile["brand"]
        + profile["device"] + profile["manufacturer"] + profile["model"]
        + profile["product"] + profile["tags"] + profile["build_type"]
        + profile["user"] + profile["resolution"] + profile["mac"]
    )
    msb = java_hash(build_str) & MASK64
    lsb = java_hash(profile["model"]) & MASK64
    uuid_part = "%032x" % ((msb << 64) | lsb)
    return hashlib.sha1(("%s|%s" % (profile["android_id"], uuid_part)).encode("utf-8")).hexdigest().upper()


def compute_x_fingerprint(x_uid, ts_ms):
    day0_ms = 86400000 * ((ts_ms // 1000 + 28800) // 86400) - 28800000
    return sha256_hex(sha256_hex("%s%s%d%d" % (AK, x_uid, ts_ms, day0_ms)))


@dataclasses.dataclass
class Stream:
    channel: str
    title: str
    live_id: str
    url: str
    rate: str
    rate_name: str
    headers: dict
    resolved_at: float


class BlockedError(RuntimeError):
    """设备身份被风控（app/start、live/v1/01、live/v1/02 4xx 或 VDN 内部错误）。"""


class Ysp4k:
    def __init__(self, app_channel=APP_CHANNEL, version=VERSION, rate=RATE,
                 ttl=300.0, timeout=15.0):
        self.app_channel = app_channel
        self.version = version
        self.rate = rate
        self.ttl = max(ttl, 0.0)
        self.timeout = timeout
        self.lock = threading.RLock()
        handlers = [
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        ]
        self.opener = urllib.request.build_opener(*handlers)
        self.streams = {}
        self._init_device()

    # ------------------------------------------------------------------ 设备身份
    def _init_device(self):
        template = TV[0]
        self.profile = build_profile(secrets.token_hex(8), random_mac(), template)
        self.x_uid = compute_x_uid(self.profile)
        self.screen_param = template["screen_param"]
        self.cast_model = template["cast_model"]
        self.xfp = ""
        self.session_key = ""
        self.cloud_guid = ""

    # ------------------------------------------------------------------ HTTP 基础
    def request(self, method, url, headers=None, data=None, timeout=None):
        req = urllib.request.Request(url, data=data, method=method)
        for key, value in (headers or {}).items():
            if value is not None:
                req.add_header(key, value)
        try:
            with self.opener.open(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return (resp.status, {k.lower(): v for k, v in resp.headers.items()},
                        raw, resp.geturl())
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            if (exc.headers.get("Content-Encoding", "") or "").lower() == "gzip":
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, raw, url
        except Exception as exc:
            raise RuntimeError("网络请求失败: %s: %s" % (type(exc).__name__, exc))

    def make_headers(self, content_type="", accept=None, ts_ms=None, uid=None):
        headers = {
            "Accept-Language": "zh-CN,zh;q=0.8",
            "Referer": "api.cctv.cn",
            "User-Agent": APP_TYPE,
            "UID": self.profile["android_id"] if uid is None else uid,
            "appChannel": self.app_channel,
            "X-Uid": self.x_uid,
            "X-Fingerprint": self.xfp,
            "X-Version": self.version,
            "X-Timestamp": str(ts_ms if ts_ms is not None else now_ms()),
            "X-Nonce": str(uuid.uuid4()),
            "Connection": "Keep-Alive",
            "Accept-Encoding": "gzip",
            "Cache-Control": "no-cache",
        }
        if accept is not None:
            headers["Accept"] = accept
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    @staticmethod
    def _json(raw):
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    def appcommon(self):
        # 对应 APK CtvitHttpParams.params()：adid=android_id, av=版本, an=应用名, ap=cctv_app_tv
        return json.dumps({"adid": self.profile["android_id"], "av": self.version,
                           "an": APP_NAME, "ap": APP_TYPE},
                          separators=(",", ":"), ensure_ascii=False)

    def post_json(self, url, body, accept="application/json", uid=None, ts_ms=None,
                  escape_slashes=False):
        text = json.dumps(body, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
        if escape_slashes:
            text = text.replace("/", "\\/")
        return self.request("POST", url,
                            self.make_headers("application/json", accept, ts_ms, uid),
                            text.encode("utf-8"))

    def post_form(self, url, pairs):
        form = urllib.parse.urlencode(pairs).encode("utf-8")
        return self.request("POST", url,
                            self.make_headers("application/x-www-form-urlencoded"), form)

    # ------------------------------------------------------------------ 上报公共体
    def common_value(self, data_time_ms, sdk_version=""):
        p = self.profile
        s = lambda v, n: str(v)[:n]
        return {
            "cctv_id": s(self.x_uid, 64),
            "device_id": s(p["android_id"], 64),
            "idfa": "",
            "idfv": "",
            "user_id": "",
            "app_key": s(REPORT_APP_KEY, 64),
            "imei": "",
            "android_id": s(p["android_id"], 64),
            "mac": s(p["mac"], 64),
            "device_builder_type": s(p["build_type"], 64),
            "device_hardware": s(p["hardware"], 64),
            "device_board": s(p["board"], 64),
            "device_brand": s(p["brand"], 64),
            "device_params": s(p["device"], 64),
            "device_display": s(p["display"], 64),
            "device_version_id": s(p["version_id"], 64),
            "device_host": s(p["host"], 128),
            "device_product": s(p["product"], 64),
            "device_tags": s(p["tags"], 64),
            "device_user": s(p["user"], 30),
            "device_fingerprint": s(p["fingerprint"], 128),
            "device_manufacturer": s(p["manufacturer"], 64),
            "device_model": s(p["report_model"], 50),
            "device_resolution": s(p["resolution"], 20),
            "system_type": "Android",
            "device_type": "TV",
            "app_language": "CHINESE",
            "app_version": s(self.version, 30),
            "sdk_version": s(sdk_version, 30),
            "os_version": "13",
            "app_channel": s(self.app_channel, 50),
            "data_time": s(data_time_ms, 13),
        }

    def collect_report(self, body):
        text = json.dumps(body, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
        p = self.profile
        headers = {
            "Content-type": "application/x-www-form-urlencoded",
            "Charset": "UTF-8",
            "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 13; %s Build/%s)"
                          % (p["model"], p["version_id"]),
            "Connection": "Keep-Alive",
            "Accept-Encoding": "gzip",
        }
        data = urllib.parse.urlencode([("info", text)]).encode("utf-8")
        status, _h, raw, _u = self.request("POST", COLLECT_REPORT, headers, data)
        if not 200 <= status < 300:
            raise RuntimeError("collect report HTTP %d: %s" % (status, short_text(raw)))

    def dictionary_obtain(self):
        headers = {
            "X-Uid": "ROOT",
            "X-Fingerprint": "ROOT",
            "X-Nonce": str(uuid.uuid4()),
            "X-Timestamp": str(now_ms()),
            "X-Version": self.version,
            "UID": "ROOT",
            "Referer": "api.cctv.cn",
            "User-Agent": APP_TYPE,
            "appChannel": "ROOT",
            "Connection": "Keep-Alive",
            "Accept-Encoding": "gzip",
        }
        status, _h, raw, _u = self.request("POST", DICTIONARY, headers, b"")
        if not 200 <= status < 300:
            raise RuntimeError("dictionary HTTP %d: %s" % (status, short_text(raw)))

    # ------------------------------------------------------------------ 启动行为链
    def app_start(self):
        ts = now_ms()
        self.xfp = compute_x_fingerprint(self.x_uid, ts)
        body = {"key": "app_start_d1", "value": self.common_value(now_ms(), "")}
        status, _h, raw, _u = self.post_json(APP_START, body, uid="", ts_ms=ts,
                                             escape_slashes=True)
        if not 200 <= status < 300:
            raise BlockedError("app/start HTTP %d: %s" % (status, short_text(raw)))
        value = self._json(raw) or {}
        data = value.get("data") if isinstance(value, dict) else None
        encrypted = data.get("key", data) if isinstance(data, dict) else data
        if not isinstance(encrypted, str) or not encrypted:
            raise BlockedError("app/start 未返回加密 key: %s" % short_text(raw))
        self.session_key = gcm_decrypt_b64(encrypted, self.xfp[:32])

    def app_event(self):
        t = now_ms()
        value = self.common_value(t, "")
        value.update({
            "event_id": "app_start",
            "event_name": "应用启动",
            "event_time": str(t),
            "network_type": "WIFI",
            "cur_version": self.version,
            "channel": self.app_channel,
            "pre_version": self.version,
        })
        status, _h, raw, _u = self.post_json(REPORT_SINGLE, {"key": "event", "value": value},
                                             uid="")
        if not 200 <= status < 300:
            raise RuntimeError("app event HTTP %d: %s" % (status, short_text(raw)))

    def _page_value(self, session_id, start_ms, end_ms):
        value = self.common_value(end_ms + 2, "")
        value.update({
            "start_time": str(start_ms),
            "end_time": str(end_ms),
            "duration": str(max(0, end_ms - start_ms)),
            "page_name": PAGE_NAME,
            "session_id": session_id,
            "network_type": "WIFI",
        })
        return value

    def page_flows(self, session_id):
        end_ms = now_ms()
        start_ms = end_ms - 1000
        self.collect_report({"key": "page_d1",
                             "value": self._page_value(session_id, start_ms, end_ms)})
        status, _h, raw, _u = self.post_json(
            REPORT_SINGLE,
            {"key": "page_d1", "value": self._page_value(session_id, start_ms, end_ms)})
        if not 200 <= status < 300:
            raise RuntimeError("page event HTTP %d: %s" % (status, short_text(raw)))

    def cloud_get(self):
        body = {"device_name": APP_NAME, "device_id": rsa_encrypt_device_id(self.x_uid)}
        status, _h, raw, _u = self.post_json(CLOUD_GET, body)
        value = self._json(raw)
        return status, value

    def cloud_register(self):
        body = {"device_name": APP_NAME, "device_id": rsa_encrypt_device_id(self.x_uid)}
        status, _h, raw, _u = self.post_json(CLOUD_REGISTER, body)
        value = self._json(raw)
        return status, value

    def cloud_registration_flow(self):
        _, value = self.cloud_get()
        code = parse_result_code(value)
        if code == RESULT_OK:
            guid = extract_guid(value)
            if guid:
                return guid
        if code not in (RESULT_NEEDS_REGISTER, RESULT_GET_INVALID):
            return ""
        last_code = None
        guid = ""
        for _ in range(2):
            _, value = self.cloud_register()
            last_code = parse_result_code(value)
            guid = extract_guid(value)
            if guid or last_code != RESULT_REGISTER_RETRY_LATER:
                break
        if guid:
            return guid
        if last_code in (RESULT_OK, RESULT_REGISTERED_ELSEWHERE, RESULT_GET_INVALID):
            _, value = self.cloud_get()
            return extract_guid(value)
        return ""

    def device_info_report(self):
        value = self.common_value(now_ms(), "")
        value.update({
            "version": self.version,
            "network_status": "WiFi",
            "device_info": "%s-%s" % (self.profile["brand"], self.profile["model"]),
            "manufacturer": self.profile["manufacturer"],
            "cpu_info": "",
            "chip_info": self.profile["hardware"],
            "ram_info": "",
            "memory_info": "",
            "system_info": "13/33",
            "guid": self.cloud_guid,
        })
        status, _h, raw, _u = self.post_json(REPORT_SINGLE,
                                             {"key": "app_device_info", "value": value})
        if not 200 <= status < 300:
            raise RuntimeError("device info HTTP %d: %s" % (status, short_text(raw)))

    def heartbeat(self):
        value = self.common_value(now_ms(), "")
        value.update({"network_type": "WiFi", "guid": self.cloud_guid, "other": ""})
        status, _h, raw, _u = self.post_json(REPORT_SINGLE,
                                             {"key": "app_heartbeat", "value": value})
        if not 200 <= status < 300:
            raise RuntimeError("heartbeat HTTP %d: %s" % (status, short_text(raw)))
        code = parse_result_code(self._json(raw))
        return "" if code is None else str(code)

    def index_flow(self):
        body = {"channel": self.app_channel, "source": "application"}
        status, _h, raw, _u = self.post_json(INDEX, body)
        if not 200 <= status < 300:
            raise RuntimeError("index HTTP %d: %s" % (status, short_text(raw)))

    def warmup(self):
        appcommon = self.appcommon()
        status, _h, raw, _u = self.post_form(DRM_CONFIG, [("appcommon", appcommon)])
        if not 200 <= status < 300:
            raise RuntimeError("drm config HTTP %d: %s" % (status, short_text(raw)))
        url = "%s?appcommon=%s" % (VERSION_CONFIG, urllib.parse.quote(appcommon, safe=""))
        headers = self.make_headers("")
        status, _h, raw, _u = self.request("GET", url, headers)
        if not 200 <= status < 300:
            raise RuntimeError("version config HTTP %d: %s" % (status, short_text(raw)))

    def bootstrap(self):
        """完整走一遍 TV 端冷启动行为链，任何一步顺序错/缺失都可能被风控判为机器人。"""
        with self.lock:
            self.cloud_guid = ""
            page_session_id = str(uuid.uuid4())
            self.collect_report({"key": "app_start_d1",
                                 "value": self.common_value(now_ms(), COLLECT_SDK_VERSION)})
            self.dictionary_obtain()
            self.app_start()
            try:
                self.app_event()
            except Exception:
                pass
            try:
                self.page_flows(page_session_id)
            except Exception:
                pass
            try:
                self.cloud_guid = self.cloud_registration_flow() or ""
            except Exception:
                self.cloud_guid = ""
            if self.cloud_guid:
                try:
                    self.device_info_report()
                except Exception:
                    pass
            self.heartbeat()
            self.index_flow()
            self.warmup()

    def prewarm(self):
        """后台预热：启动链与频道无关，可在服务启动时提前跑完，首个请求只剩业务接口。"""
        with self.lock:
            if self.session_key:
                return
            try:
                self.bootstrap()
                print("预热完成: 设备会话已就绪（首个频道无需再等启动链）", flush=True)
            except Exception as exc:
                print("预热失败: %s（首次请求时会重试）" % short_text(str(exc), 120), flush=True)

    # ------------------------------------------------------------------ 业务接口
    def live_v1_01(self, live_id):
        body = {
            "screenParam": self.screen_param,
            "rate": "",
            "systemType": "ios",
            "model": self.cast_model,
            "id": live_id,
            "userId": LIVE_USER_ID,
            "clientSign": "cctvVideo",
            "deviceId": {"serial": "", "imei": "", "android_id": ""},
        }
        status, _h, raw, _u = self.post_json(LIVE_V1_01, body)
        if 400 <= status < 500:
            raise BlockedError("live/v1/01 HTTP %d: %s" % (status, short_text(raw)))
        if not 200 <= status < 300:
            raise RuntimeError("live/v1/01 HTTP %d: %s" % (status, short_text(raw)))
        value = self._json(raw) or {}
        videos = (value.get("data") or {}).get("videoList") or []
        video = next((v for v in videos if v.get("rate") == self.rate), None) or (videos[0] if videos else None)
        if not video:
            raise RuntimeError("live/v1/01 未下发可用码率: %s" % short_text(raw))
        raw_url = video.get("url", "")
        if raw_url.startswith("http://") or raw_url.startswith("https://"):
            url = raw_url
        else:
            url = gcm_decrypt_b64(raw_url, self.session_key)
        return {"url": url, "rate": video.get("rate", ""), "rate_name": video.get("rateName", "")}

    def live_v1_02(self):
        # 实测：body {"guid": AES-GCM(session_key, "")}（空串的密文）返回 200 + appSecret；
        # 同一设备紧接着传加密后的 CLOUD_GUID 却 400（边缘静态 {"result":"400"}）。
        # 这里先发空串密文，失败再退回加密 cloud_guid，两种都失败才判设备被拒。
        last = ""
        for plain in ("", self.cloud_guid or ""):
            body = {"guid": gcm_encrypt_b64(plain, self.session_key)}
            status, _h, raw, _u = self.post_json(LIVE_V1_02, body)
            if 200 <= status < 300:
                value = self._json(raw) or {}
                data = value.get("data") or {}
                encrypted = data.get("appSecret") or data.get("app_secret") or ""
                if encrypted:
                    return gcm_decrypt_b64(encrypted, self.session_key)
                last = "未返回 appSecret: " + short_text(raw)
                continue
            last = "HTTP %d: %s" % (status, short_text(raw))
            if not 400 <= status < 500:
                break
        raise BlockedError("live/v1/02 失败: " + last)

    def vdn_getstream(self, live_url, app_secret):
        rnd = "%08x-0000-%04x-0000-00000000%04x" % (
            secrets.randbits(32), secrets.randbits(32) & 0xFFFF, secrets.randbits(32) & 0xFFFF)
        app_sign = md5_hex("%s%s%s" % (AK, app_secret, rnd))
        headers = self.make_headers("application/x-www-form-urlencoded")
        headers.update({"APPID": AK, "APPSIGN": app_sign, "APPRANDOMSTR": rnd})
        # 表单两字段与 APK 一致：公共参数 appcommon + url（CtvitHttpParams 的 appcommon 会并入 FieldMap）
        form = urllib.parse.urlencode([("appcommon", self.appcommon()), ("url", live_url)]).encode("utf-8")
        status, _h, raw, _u = self.request("POST", VDN_GETSTREAM, headers, form)
        if 400 <= status < 500:
            raise BlockedError("VDN getstream HTTP %d: %s" % (status, short_text(raw)))
        if not 200 <= status < 300:
            raise RuntimeError("VDN getstream HTTP %d: %s" % (status, short_text(raw)))
        value = self._json(raw) or {}
        final_url = value.get("url") if isinstance(value, dict) else None
        if str(value.get("succeed", "")).strip('"') == "1" and isinstance(final_url, str) and final_url:
            return final_url, app_sign, rnd
        raise BlockedError("VDN 未返回最终地址: %s" % short_text(raw, 400))

    # ------------------------------------------------------------------ 解析与缓存
    def resolve(self, channel):
        live_id, title, _group = CHANNELS[channel]
        with self.lock:
            cached = self.streams.get(channel)
            if cached and time.time() - cached.resolved_at < self.ttl:
                return cached
            if not self.session_key:
                self.bootstrap()
            stream = self.resolve_once(channel, title, live_id)
            self.streams[channel] = stream
            return stream

    def resolve_once(self, channel, title, live_id):
        info = self.live_v1_01(live_id)
        app_secret = self.live_v1_02()
        final_url, app_sign, rnd = self.vdn_getstream(info["url"], app_secret)
        return Stream(
            channel=channel, title=title, live_id=live_id, url=final_url,
            rate=info["rate"], rate_name=info["rate_name"],
            headers={
                "UID": self.profile["android_id"],
                "APPID": AK,
                "Referer": "api.cctv.cn",
                "User-Agent": APP_TYPE,
                "APPRANDOMSTR": rnd,
                "APPSIGN": app_sign,
            },
            resolved_at=time.time(),
        )

    def playback_headers_for(self, target_url):
        """给 /proxy.ts 用：按分片 URL 归属的频道找回当时换链接的签名头。"""
        parsed = urllib.parse.urlsplit(target_url)
        host = (parsed.hostname or "").lower()
        path = parsed.path
        with self.lock:
            same_host = None
            for stream in self.streams.values():
                sp = urllib.parse.urlsplit(stream.url)
                if (sp.hostname or "").lower() != host:
                    continue
                prefix = sp.path[:-len(".m3u8")] if sp.path.lower().endswith(".m3u8") else sp.path
                if prefix and path.startswith(prefix):
                    return dict(stream.headers)
                if same_host is None:
                    same_host = dict(stream.headers)
            if same_host is not None:
                return same_host
            uid = self.profile["android_id"]
        if "liveali" in host or "liveten" in host:
            raise RuntimeError("缺少该 CDN 主机的签名播放头（链接可能已过期）")
        return {"UID": uid, "APPID": AK, "Referer": "api.cctv.cn", "User-Agent": APP_TYPE}

    def fetch_playlist_text(self, stream):
        parsed = urllib.parse.urlsplit(stream.url)
        if parsed.scheme not in ("http", "https"):
            raise RuntimeError("上游播放地址协议异常: %s" % stream.url[:80])
        status, _h, body, final_url = self.request("GET", stream.url, stream.headers)
        if not 200 <= status < 300:
            raise RuntimeError("上游 m3u8 HTTP %d" % status)
        text = body.decode("utf-8", "replace")
        if "#EXTM3U" not in text:
            raise RuntimeError("上游返回的不是 m3u8: %s" % short_text(text, 120))
        return text, final_url


def parse_result_code(value):
    if isinstance(value, dict):
        for key in ("result", "code", "errCode", "errcode", "ret"):
            if key in value:
                raw = value[key]
                if isinstance(raw, bool):
                    continue
                if isinstance(raw, int):
                    return raw
                if isinstance(raw, str):
                    try:
                        return int(raw)
                    except ValueError:
                        pass
        for key in ("data", "error", "response"):
            if key in value:
                found = parse_result_code(value[key])
                if found is not None:
                    return found
    return None


def extract_guid(value):
    if isinstance(value, dict):
        data = value.get("data")
        if isinstance(data, dict):
            guid = data.get("guid")
            if isinstance(guid, str):
                return guid
    return ""


class ProxyServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    client = None


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "YSP4K/3.0"

    def log_message(self, *args):
        pass

    def send(self, code, body, ctype="application/vnd.apple.mpegurl", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def text(self, code, text):
        self.send(code, text, "text/plain; charset=utf-8")

    @property
    def origin(self):
        return "http://" + self.headers["Host"]

    def rewrite(self, text, final_url, headers=None):
        """把 m3u8 里的分片改写为 /proxy.ts?ts=<base64url(JSON{u:url,h:签名头})>。

        token 内嵌该分片要用的签名头（UID/APPID/APPRANDOMSTR/APPSIGN/Referer/
        User-Agent），由本脚本在 /proxy.ts 转发时带上。
        """
        origin = self.origin
        out = []
        for line in text.replace("\r\n", "\n").splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("#"):
                out.append(line)
                continue
            url = urllib.parse.urljoin(final_url, line)
            token = b64u_encode(encode_ts_token(url, headers or {}))
            out.append("%s/proxy.ts?ts=%s" % (origin, token))
        return "\n".join(out) + "\n"

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        client = self.server.client
        parsed = urllib.parse.urlsplit(self.path)
        path, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/live.m3u8":
                if "id" in query:
                    self.playlist(client, query["id"][0])
                else:
                    self.live()
            elif path in ("/proxy.ts", "/proxy"):
                token = query.get("ts", query.get("url", [None]))[0]
                if not token:
                    self.text(400, "missing proxy ts token\n")
                    return
                target, headers = decode_ts_token(token)
                self.proxy_ts(client, target, headers)
            else:
                self.text(404, "not found\n")
        except BlockedError as exc:
            self.text(503, "blocked: %s\n" % exc)
        except Exception as exc:
            self.text(502, "error: %s\n" % exc)

    def live(self):
        origin = self.origin
        body = "#EXTM3U\n" + "".join(
            '#EXTINF:-1 tvg-id="%s" group-title="%s",%s\n%s/live.m3u8?id=%s\n'
            % (k, g, n, origin, k) for k, (_, n, g) in CHANNELS.items())
        self.send(200, body)

    def follow_master(self, client, stream, text, final_url):
        """遇到主列表（EXT-X-STREAM-INF）时跟随第一个子列表，取到媒体列表为止。"""
        for _ in range(3):
            lines = [ln.strip() for ln in text.replace("\r\n", "\n").splitlines()]
            variant = ""
            for i, line in enumerate(lines):
                if line.startswith("#EXT-X-STREAM-INF"):
                    rest = [ln for ln in lines[i + 1:] if ln]
                    if rest and not rest[0].startswith("#"):
                        variant = urllib.parse.urljoin(final_url, rest[0])
                    break
            if not variant:
                return text, final_url
            text, final_url = client.fetch_playlist_text(
                dataclasses.replace(stream, url=variant))
        return text, final_url

    def playlist(self, client, channel):
        stream = client.resolve(channel)
        text, final_url = client.fetch_playlist_text(stream)
        text, final_url = self.follow_master(client, stream, text, final_url)
        extra = {"X-Stream-Rate": stream.rate or "",
                 "X-Stream-Name": urllib.parse.quote(stream.rate_name or "")}
        self.send(200, self.rewrite(text, final_url, stream.headers), extra=extra)

    def proxy_ts(self, client, target, headers=None):
        # token 自带签名头时优先用；否则按分片归属的频道回查
        headers = dict(headers) if headers else client.playback_headers_for(target)
        # Range 透传给上游，播放器拖动时不用整片重下
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        status, rh, body, _ = client.request(
            "GET", target, headers, timeout=max(client.timeout, 30.0))
        ctype = rh.get("content-type") or "video/mp2t"
        extra = {}
        for key in ("content-range", "accept-ranges"):
            if rh.get(key):
                extra[key] = rh[key]
        self.send(status, body, ctype, extra=extra)


def encode_ts_token(url, headers):
    """分片 token：JSON {u, h}（url + 签名头）。"""
    payload = json.dumps({"u": url, "h": headers or {}}, separators=(",", ":"), ensure_ascii=False)
    return payload.encode("utf-8")


def decode_ts_token(token):
    """解析 JSON {u, h} token，返回 (url, headers)。"""
    try:
        text = b64u_decode(token).decode("utf-8")
    except Exception as exc:
        raise RuntimeError("invalid proxy ts token: %s" % exc)
    try:
        obj = json.loads(text)
    except ValueError as exc:
        raise RuntimeError("invalid proxy ts token json: %s" % exc)
    if not isinstance(obj, dict):
        raise RuntimeError("proxy ts token must be a JSON object")
    value = obj.get("u")
    if not isinstance(value, str) or not value:
        raise RuntimeError("proxy ts token missing u")
    h = obj.get("h")
    headers = {str(k): str(v) for k, v in h.items()} if isinstance(h, dict) else {}
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RuntimeError("proxy ts token is not an http(s) URL")
    if not parsed.path.lower().endswith(".ts"):
        raise RuntimeError("proxy ts URL is not a .ts segment")
    return value, headers


if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8080
    server = ProxyServer(("127.0.0.1", port), ProxyHandler)
    server.client = Ysp4k()
    print("央视频 4K 直播代理已启动: http://127.0.0.1:%d/live.m3u8" % port, flush=True)
    if os.environ.get("YSP_PREWARM", "1") != "0":
        threading.Thread(target=server.client.prewarm, daemon=True).start()
    server.serve_forever()
