#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
央视频 CCTV-4K / 8K / 16-4K 真 4K 直播本地代理

    python yangshipin_4k.py                          启动，默认 8080
    python yangshipin_4k.py --port 8080              指定端口

服务接口:
    /live.m3u8               全部频道

原理: 手机 APP 的 bkliveinfo 接口只下发 1080P H.264，真 4K 只在投屏助手 TV 端的
设备协议里。脚本生成一台虚拟 8K 电视（Sony XR-75Z9J，7680-4320-260 屏参），
app/start/v1/01 建立会话并用 X-Fingerprint 前 32 位解出 session_key；
cloudps/device/v2 用 RSA-OAEP-SHA256 加密 X-Uid 注册云端电视拿到 cloud_guid；
live/v1/01 选 rate=36p 档位解出上游地址；live/v1/02 解出 appSecret；
ytpvdn getstream 以 APPSIGN=md5(APPID+appSecret+随机串) 签名换最终 m3u8。
真 4K 流为 HEVC 3840x2160 约 36Mbps，音频是 stream_type 0xd5 的 AV3A 菁彩声
轨加一条 AAC 轨。AES-256-GCM 与 RSA-OAEP-SHA256 均为纯 Python 内置实现，只用
标准库。服务端按设备与出口 IP 做配额风控，live/v1/01 返回 HTTP 400 时换新设备
或出口 IP、等待冷却；每个频道地址缓存 300 秒。
"""
import base64
import binascii
import dataclasses
import functools
import hashlib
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

APP_CHANNEL = "CCTV"  # Manifest meta-data CCTV_TV_CHANNEL
VERSION = "1.4.2"     # yspdstpzs versionName
RATE = "36p"

# key: (live_id, 名称, 分组)
CHANNELS = {
    "cctv4k": ("Live1767871224782105", "CCTV-4K 超高清", "央视频 4K"),
    "cctv8k": ("Live1688400593818102", "CCTV-8K", "央视频 4K"),
    "cctv164k": ("Live1704966749996185", "CCTV-16 4K", "央视频 4K"),
}


TV = {
    "brand": "Sony",
    "manufacturer": "Sony",
    "model": "XR-75Z9J",
    "report_model": "XR75Z9J",
    "hardware": "mt5895",
    "board": "mt5895",
    "version_id": "SONYTV.2021.XR_75Z9J",
    "screen_param": "7680-4320-260",
    "cast_model": "XR-75Z9J",
}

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
def build_profile(android_id, mac):
    t = TV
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


class Ysp4k:
    def __init__(self, app_channel=APP_CHANNEL, version=VERSION, rate=RATE,
                 ttl=300.0, timeout=10.0):
        self.profile = build_profile(secrets.token_hex(8), random_mac())
        self.x_uid = compute_x_uid(self.profile)
        self.screen_param = TV["screen_param"]
        self.cast_model = TV["cast_model"]
        self.cloud_guid = ""
        self.app_channel = app_channel
        self.version = version
        self.rate = rate
        self.ttl = max(ttl, 0.0)
        self.timeout = timeout
        self.lock = threading.RLock()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.xfp = ""
        self.session_key = ""
        self.streams = {}

    def request(self, method, url, headers=None, data=None, timeout=None):
        req = urllib.request.Request(url, data=data, method=method)
        for key, value in (headers or {}).items():
            if value is not None:
                req.add_header(key, value)
        try:
            with self.opener.open(req, timeout=timeout or self.timeout) as resp:
                return (resp.status, {k.lower(): v for k, v in resp.headers.items()},
                        resp.read(), resp.geturl())
        except urllib.error.HTTPError as exc:
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read(), url
        except Exception as exc:
            raise RuntimeError("网络请求失败: %s: %s" % (type(exc).__name__, exc))

    def make_headers(self, content_type="", accept=None, ts_ms=None, uid=None):
        headers = {
            "X-Timestamp": str(ts_ms if ts_ms is not None else now_ms()),
            "X-Nonce": str(uuid.uuid4()),
            "Accept-Language": "zh-CN,zh;q=0.8",
            "Referer": "api.cctv.cn",
            "User-Agent": APP_TYPE,
            "UID": self.profile["android_id"] if uid is None else uid,
            "appChannel": self.app_channel,
            "X-Uid": self.x_uid,
            "X-Fingerprint": self.xfp,
            "X-Version": self.version,
            "Connection": "Keep-Alive",
            "Cache-Control": "no-cache",
        }
        if accept is not None:
            headers["Accept"] = accept
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def post_json(self, url, body, accept="application/json"):
        payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False, sort_keys=True).encode("utf-8")
        status, _headers, raw, _url = self.request(
            "POST", url, self.make_headers("application/json", accept), payload)
        return status, raw

    @staticmethod
    def loads(raw):
        return json.loads(raw.decode("utf-8"))

    def common_value(self, data_time_ms):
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
            "sdk_version": "",
            "os_version": "13",
            "app_channel": s(self.app_channel, 50),
            "data_time": s(data_time_ms, 13),
        }

    def app_start(self):
        ts = now_ms()
        self.xfp = compute_x_fingerprint(self.x_uid, ts)
        body = {"key": "app_start_d1", "value": self.common_value(now_ms())}
        payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False,
                             sort_keys=True).replace("/", "\\/").encode("utf-8")
        status, _, raw, _ = self.request("POST", APP_START,
                                         self.make_headers("application/json", "application/json", ts, ""), payload)
        value = self.loads(raw)
        if not 200 <= status < 300:
            raise RuntimeError("app/start HTTP %d: %s" % (status, short_text(raw)))
        self.session_key = gcm_decrypt_b64(value["data"]["key"], self.xfp[:32])

    def cloud_register(self):
        body = {"device_name": APP_NAME, "device_id": rsa_encrypt_device_id(self.x_uid)}
        status, raw = self.post_json(CLOUD_REGISTER, body)
        return self.loads(raw)["data"]["guid"]

    def bootstrap(self):
        with self.lock:
            self.app_start()
            self.cloud_guid = self.cloud_register()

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
        status, raw = self.post_json(LIVE_V1_01, body)
        if status == 400:
            raise RuntimeError("live/v1/01 HTTP 400: %s" % short_text(raw))
        if status in (401, 403):
            raise RuntimeError(401, "live/v1/01 HTTP %d: %s" % (status, short_text(raw)))
        if not 200 <= status < 300:
            raise RuntimeError("live/v1/01 HTTP %d: %s" % (status, short_text(raw)))
        value = self.loads(raw)
        videos = value["data"]["videoList"]
        video = next((v for v in videos if v.get("rate") == self.rate), videos[0])
        return {
            "url": gcm_decrypt_b64(video["url"], self.session_key),
            "rate": video.get("rate", ""),
            "rate_name": video.get("rateName", ""),
        }

    def live_v1_02(self):
        status, raw = self.post_json(LIVE_V1_02, {"guid": gcm_encrypt_b64("", self.session_key)})
        if status in (401, 403):
            raise RuntimeError(401, "live/v1/02 HTTP %d: %s" % (status, short_text(raw)))
        if not 200 <= status < 300:
            raise RuntimeError("live/v1/02 HTTP %d: %s" % (status, short_text(raw)))
        return gcm_decrypt_b64(self.loads(raw)["data"]["appSecret"], self.session_key)

    def vdn_getstream(self, live_url, app_secret):
        rnd = "%08x-0000-%04x-0000-00000000%04x" % (
            secrets.randbits(32), secrets.randbits(32) & 0xFFFF, secrets.randbits(32) & 0xFFFF)
        app_sign = md5_hex("%s%s%s" % (AK, app_secret, rnd))
        headers = self.make_headers("application/x-www-form-urlencoded")
        headers.update({"APPID": AK, "APPSIGN": app_sign, "APPRANDOMSTR": rnd})
        appcommon = json.dumps({"adid": "", "av": self.version, "an": APP_NAME, "ap": APP_TYPE},
                               separators=(",", ":"), ensure_ascii=False, sort_keys=True)
        form = urllib.parse.urlencode([("appcommon", appcommon), ("url", live_url)]).encode("utf-8")
        status, _, raw, _ = self.request("POST", VDN_GETSTREAM, headers, form)
        value = self.loads(raw)
        if not 200 <= status < 300:
            raise RuntimeError("VDN getstream HTTP %d: %s" % (status, short_text(raw)))
        if isinstance(value, dict):
            final_url = value.get("url")
            if str(value.get("succeed", "")).strip('"') == "1" and isinstance(final_url, str) and final_url:
                return final_url, app_sign, rnd
            if str(value.get("error_code")) == "3" or value.get("error_desc") == "内部错误":
                raise RuntimeError(401, "VDN 返回内部错误: %s" % short_text(raw))
        raise RuntimeError("VDN 未返回最终地址: %s" % short_text(raw, 400))

    def resolve(self, channel):
        live_id, title, _group = CHANNELS[channel]
        with self.lock:
            cached = self.streams.get(channel)
            if cached and time.time() - cached.resolved_at < self.ttl:
                return cached
            try:
                stream = self.resolve_once(channel, title, live_id)
            except RuntimeError as exc:
                if not exc.args or exc.args[0] != 401:
                    raise
                self.session_key = ""
                self.bootstrap()
                stream = self.resolve_once(channel, title, live_id)
            self.streams[channel] = stream
            return stream

    def resolve_once(self, channel, title, live_id):
        if not self.session_key:
            self.bootstrap()
        info = self.live_v1_01(live_id)
        app_secret = self.live_v1_02()
        final_url, app_sign, rnd = self.vdn_getstream(info["url"], app_secret)
        stream = Stream(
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
        return stream

    def fetch_playlist_text(self, stream):
        status, _h, body, final_url = self.request("GET", stream.url, stream.headers)
        if not 200 <= status < 300:
            raise RuntimeError("上游 m3u8 HTTP %d" % status)
        text = body.decode("utf-8", "replace")
        if "#EXTM3U" not in text:
            raise RuntimeError("上游返回的不是 m3u8: %s" % short_text(text, 120))
        return text, final_url


class ProxyServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    client = None


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "YSP4K/1.0"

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

    def rewrite(self, text, final_url, channel):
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
            enc = b64u_encode(url.encode("utf-8"))
            kind = "media.m3u8" if ".m3u8" in urllib.parse.urlsplit(url).path else "seg"
            out.append("%s/%s?ch=%s&u=%s" % (origin, kind, channel, enc))
        return "\n".join(out) + "\n"

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        client = self.server.client
        parsed = urllib.parse.urlsplit(self.path)
        path, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        if path == "/live.m3u8":
            if "id" in query:
                self.playlist(client, query["id"][0])
            else:
                self.live()
        elif path == "/seg":
            self.segment(client, query)
        elif path == "/media.m3u8":
            self.nested(client, query)
        else:
            self.text(404, "not found\n")

    def live(self):
        origin = self.origin
        body = "#EXTM3U\n" + "".join(
            '#EXTINF:-1 tvg-id="%s" group-title="%s",%s\n%s/live.m3u8?id=%s\n'
            % (k, g, n, origin, k) for k, (_, n, g) in CHANNELS.items())
        self.send(200, body)

    def playlist(self, client, channel):
        stream = client.resolve(channel)
        text, final_url = client.fetch_playlist_text(stream)
        extra = {"X-Stream-Rate": stream.rate or "",
                 "X-Stream-Name": urllib.parse.quote(stream.rate_name or "")}
        self.send(200, self.rewrite(text, final_url, channel), extra=extra)

    def nested(self, client, query):
        channel = query["ch"][0]
        target = b64u_decode(query["u"][0]).decode("utf-8")
        stream = client.resolve(channel)
        text, final_url = client.fetch_playlist_text(dataclasses.replace(stream, url=target))
        self.send(200, self.rewrite(text, final_url, channel))

    def segment(self, client, query):
        channel = query["ch"][0]
        target = b64u_decode(query["u"][0]).decode("utf-8")
        stream = client.resolve(channel)
        status, rh, body, _ = client.request("GET", target, stream.headers, timeout=max(client.timeout, 30.0))
        self.send(status, body, rh.get("content-type", "video/mp2t"))


if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8080
    server = ProxyServer(("127.0.0.1", port), ProxyHandler)
    server.client = Ysp4k()
    print("央视频 4K 直播代理已启动: http://127.0.0.1:%d/live.m3u8" % port, flush=True)
    server.serve_forever()
