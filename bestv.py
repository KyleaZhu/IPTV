#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
百视通(BestTV) 直播本地代理

    python bestv.py               启动，默认 8080
    python bestv.py --port 8099   指定端口

服务接口:
    /live.m3u8               全部频道

原理: 接口请求参数经 AES-128-ECB 加密后 POST 到 bp-api.bestv.cn，响应同样
AES 加密后返回；请求头 sign 由 channelId/path/secret/time/userId 按参数名
排序拼接取 md5，secret 随毫秒时间戳在 100 张映射表中轮换；播放地址再追加
/content/remote/auth 的签名参数。服务端时间与本地偏差过大时按响应 Date 头校正重试。
分片地址相对 m3u8 给出，返回前展开为官方 CDN 绝对地址。
"""
import base64
import hashlib
import json
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BT_AES_KEY = b"UITN25LMUQC436IM"
BT_API_HOST = "https://bp-api.bestv.cn"
BT_LIST_PATH = "/cms/api/live/channels/v3"
BT_AUTH_PATH = "/content/remote/auth"
UA = "bestv app android 5007 xiaomi"
TZ = timezone(timedelta(hours=8))

# key: (频道ID, 名称, 分组)
CHANNELS = {
    "dfws": (2030, "东方卫视", "百视通"),
    "xwzh": (20, "新闻综合", "百视通"),
    "dspd": (18, "都市频道", "百视通"),
    "xjs": (1600, "新纪实", "百视通"),
    "wxty": (1605, "五星体育", "百视通"),
    "mdy": (1601, "魔都眼", "百视通"),
    "ash": (2029, "爱上海", "百视通"),
    "dycj": (21, "第一财经", "百视通"),
}

SECRET_KEY = "C8F5954G8B61A93EDT4594BB8C318852"
SECRET_MAP = [
    "0e4dac5a9587862b0706c5fd2465c0de", "d61ebbbb86f1434da9f70d549acc2a51",
    "0944fdccd6a0592c26498b53cf5ca564", "5ebcded7a926a8aecef837da950e901d",
    "3aaaf179684e76891b7eefe879c60dbd", "a9b8892ec540ac8014bab7e31419846b",
    "1946523d695215c891b4db1baac57606", "08ec7a511efbcf961bc0a4db771fe775",
    "813566ca8ef495a773869937adfc37bc", "705a32e119c381f76a079528fdb98660",
    "5b555a8cf74ecbebe022634ac4475e9e", "b9e16f7cf90b4bad33e4247ae9dbb675",
    "8767c472b0d54fa8de350bca92e5c403", "70d688e91cbdc0c57c0d1eac2a059b95",
    "d7fc2bdc9da814880e684cdb96f087fc", "402e00375ae5e821ef993f1e33f46149",
    "1992fa692dc6208065b01d5f5accf4d9", "9b64148ddbfe80305e7f7f5aa709cdf3",
    "a9d02865540436d7bf1c362e475f44fa", "8f5202ae0c05cf9d2db991aa1c8ebdee",
    "78ae59b3fb7363e0ac3aa77e9736b70b", "4584bb877e2130e9182984d93fbfd11c",
    "2ff1cac36d3c32d05ab1c6a15027bc3a", "7e4fa45d670e3e57a89af229d100f1ae",
    "6de82fdbffa640f61b2ad94b7dee042e", "f5fda1a2b25cc96bdb84f9adb1d588c4",
    "45e017b5f10a8a7fdeef88c58d072301", "6ed9f5536c2b2629738ac3af8556cdbe",
    "f24588cbbe0761afa9814fd53533b256", "4dba9e56114a833d558751761eed701a",
    "d29341713aea7c6b7bf75a276aa87e55", "fa3ab58376c82628b83f4d9ba551f25f",
    "3a893a448ffc6ee22907de39aab533d9", "bef3a51e337d2acec41b4bcb7cfd6053",
    "591cae3bd6f0dbed5a6f24f93a35e6e2", "63b4282077391fd9f93edf1b07c75bbb",
    "5c06682220931ed92f934ea7fbe3732a", "c1d0f242fa25a6f028140e92ea57caa3",
    "08dd8053eb956944e11b99230a677ff2", "4bbbaef52ecb05a10bd9a38984465320",
    "725f772c39531cc7d955c1e88837e5ea", "1bf10c1041c200ef8ced85300ebb25b5",
    "e10bdefd8c215d429f5a8a4559c9fe58", "87ca992923d167a273e89c357e530aed",
    "2949296af9f6dcfd5762327338ebb2e6", "51ead2e3602df8f03ae41568e93d5c06",
    "cf38d47ae6bfaad40e6ff9d3a72c31b7", "748e3069dfa76af8ed2f483bb92ea0f4",
    "f2fc9fda5ba50ec797890beb3847238f", "35ba34bf50504247d468bb08fa71b40d",
    "351726b36f8d30c49d689019e971f8d5", "cababace4c27ada5b7195b9cfaf3cf4c",
    "ebbc3adb201dfc9377a4ea208eba25ba", "6352ef314727a9a49cdc87e40b382677",
    "8966f920da5493871ccd7577db412e73", "2e86693d8cdca2b6390e862f8f9c214a",
    "bf62322fc11eb63b13fb364b7558f00b", "133ad3ddc84e17ed730d61f2108cb5c2",
    "2051149a8576f535945e23555f01d2d5", "7f7dd361f0c3fcf8592e0b50bcf31335",
    "5602082d8d339cee58783034e9b7faad", "c3e0183e9c3849a897f76d843319ca0b",
    "ad3273685fa8a446a442419b247378d6", "743f063788861728c7e3b29b01b3861c",
    "17b9eadd0a31dbf0fbf7d2c9d5bc2b3b", "52f335d66a28a5050143cdcd8c0f544e",
    "88448fb63e44e00557c4ccdf85c54b3c0", "c6c83221c08d5ba7050213226e58e109",
    "6d51f5f61279ab7814f6aed73e0450b3", "244d95ac06d362afa637bf7d56a015f5",
    "8edc1ee68eb912f403e4f044d6630c49", "4c31b954aaa5ccff2a2beb9431623c3e",
    "8faa3e493ccebdc078b982ddd7a01d20", "27c611db9a4242a8a51562a8844a9e98",
    "94ee89f9ad2ae75e184a625a4aaa3066", "b2e18bde35433f8da4ec5bf524ad0692",
    "70f838d9b31a3b90636b3c6a6a9f52ef", "47716fc9e9ce1381859b5457f7f2f1eb",
    "93359a14fe077d49db706fb5f0f703ba", "31b30b04d3c97e3f580e5a5804ba9a10",
    "175570f0f15996b727ed5bd22066b67d", "e7c5b336a5987b63fa8f4fa2750cc1c1",
    "c00b255fd552e080bdeb7cc686f72d63", "58c51cf571c422a8084e8e7adb015e87",
    "4fd5e52dcad89d8257cb43f02ac7eac6", "5675f0b9b1c1b00551fdd8a975e0d1fe",
    "15eff27e3713649a2435cfc6979c1165", "e5709ef71ef3ceba79128175c1ba1ae6",
    "621ebd0a9d2645776b3e85637b139bca", "4c9c6e4b0a3391cfcadd150b934d9de7",
    "a1b678c015db6b46e862f544f2d25d9a", "13971b09f82c240ba1dad9b3008ea8dc",
    "3a3fa967a4c78b61d42f2c0849072ee4", "5c50d50829c7f4cebb56f87c023045da",
    "695d6346826764d87aa584af0fd6ae2d", "2a0fa8cf1b716bbe3ad4cc54e2c57008",
    "ed48ac7bbd19339eed8f64765e411d8b", "eaf3a42b175b37e71e3938467efd1364",
    "4bef874b98ab7d98c3a987a7d7888dfa", "3bd43e4b28686bd00ddf315a118f21d0",
]


# AES-128（纯 Python，ECB，PKCS7 补齐）
def _gmul(a, b):
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return p & 0xFF


def _gf_pow(a, n):
    r = 1
    while n:
        if n & 1:
            r = _gmul(r, a)
        a = _gmul(a, a)
        n >>= 1
    return r


_SBOX = [0] * 256
_RSBOX = [0] * 256
for _x in range(256):
    _inv = 0 if _x == 0 else _gf_pow(_x, 254)
    _v = _inv ^ ((_inv << 1) | (_inv >> 7)) ^ ((_inv << 2) | (_inv >> 6)) ^ \
         ((_inv << 3) | (_inv >> 5)) ^ ((_inv << 4) | (_inv >> 4))
    _v = (_v ^ 0x63) & 0xFF
    _SBOX[_x] = _v
    _RSBOX[_v] = _x

_T2 = [_gmul(i, 2) for i in range(256)]
_T3 = [_gmul(i, 3) for i in range(256)]
_T9 = [_gmul(i, 9) for i in range(256)]
_T11 = [_gmul(i, 11) for i in range(256)]
_T13 = [_gmul(i, 13) for i in range(256)]
_T14 = [_gmul(i, 14) for i in range(256)]


def _expand_key(key):
    w = [[key[4 * i], key[4 * i + 1], key[4 * i + 2], key[4 * i + 3]] for i in range(4)]
    rcon = 1
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = [_SBOX[t[1]], _SBOX[t[2]], _SBOX[t[3]], _SBOX[t[0]]]
            t[0] ^= rcon
            rcon = _gmul(rcon, 2)
        w.append([w[i - 4][j] ^ t[j] for j in range(4)])
    return [tuple(b for word in w[4 * r:4 * r + 4] for b in word) for r in range(11)]


def _encrypt_block(block, rk):
    s = list(block)
    for i in range(16):
        s[i] ^= rk[0][i]
    for rnd in range(1, 11):
        t = [0] * 16
        for r in range(4):
            for c in range(4):
                t[r + 4 * c] = _SBOX[s[r + 4 * ((c + r) % 4)]]
        s = t
        if rnd != 10:
            for c in range(4):
                a0, a1, a2, a3 = s[4 * c:4 * c + 4]
                s[4 * c] = _T2[a0] ^ _T3[a1] ^ a2 ^ a3
                s[4 * c + 1] = a0 ^ _T2[a1] ^ _T3[a2] ^ a3
                s[4 * c + 2] = a0 ^ a1 ^ _T2[a2] ^ _T3[a3]
                s[4 * c + 3] = _T3[a0] ^ a1 ^ a2 ^ _T2[a3]
        for i in range(16):
            s[i] ^= rk[rnd][i]
    return bytes(s)


def _decrypt_block(block, rk):
    s = list(block)
    for i in range(16):
        s[i] ^= rk[10][i]
    for rnd in range(9, -1, -1):
        t = [0] * 16
        for r in range(4):
            for c in range(4):
                t[r + 4 * ((c + r) % 4)] = _RSBOX[s[r + 4 * c]]
        s = t
        for i in range(16):
            s[i] ^= rk[rnd][i]
        if rnd != 0:
            for c in range(4):
                a0, a1, a2, a3 = s[4 * c:4 * c + 4]
                s[4 * c] = _T14[a0] ^ _T11[a1] ^ _T13[a2] ^ _T9[a3]
                s[4 * c + 1] = _T9[a0] ^ _T14[a1] ^ _T11[a2] ^ _T13[a3]
                s[4 * c + 2] = _T13[a0] ^ _T9[a1] ^ _T14[a2] ^ _T11[a3]
                s[4 * c + 3] = _T11[a0] ^ _T13[a1] ^ _T9[a2] ^ _T14[a3]
    return bytes(s)


def aes_encrypt(data, key):
    rk = _expand_key(key)
    return b"".join(_encrypt_block(data[i:i + 16], rk) for i in range(0, len(data), 16))


def aes_decrypt(data, key):
    rk = _expand_key(key)
    return b"".join(_decrypt_block(data[i:i + 16], rk) for i in range(0, len(data), 16))


def pad16(data):
    p = 16 - (len(data) % 16)
    return data + bytes([p]) * p


def encrypt_params(data):
    return base64.b64encode(aes_encrypt(pad16(data.encode("utf-8")), BT_AES_KEY)).decode("ascii")


def decrypt_params(encrypted):
    raw = base64.b64decode(encrypted, validate=True)
    plain = aes_decrypt(raw, BT_AES_KEY)
    pad = plain[-1]
    if 1 <= pad <= 16 and len(plain) > pad:
        plain = plain[:-pad]
    return plain.decode("utf-8", "replace")


# 签名
def calculate_secret(timestamp):
    return SECRET_MAP[(77 + int(timestamp)) % 100]


def generate_sign(params):
    parts = []
    for key in sorted(params):
        if key == "sign":
            continue
        value = str(params[key])
        if value in ("", "null"):
            continue
        if (value[0] == "{" and value[-1] == "}") or (value[0] == "[" and value[-1] == "]"):
            continue
        parts.append("%s=%s" % (key, value))
    return hashlib.md5(("&".join(parts) + SECRET_KEY).encode("utf-8")).hexdigest()


def generate_header_sign(path, timestamp):
    secret = calculate_secret(timestamp)
    params = {
        "channelId": "199999",
        "path": path,
        "secret": secret,
        "time": str(timestamp),
        "userId": "0",
    }
    parts = ["%s=%s" % (k, params[k]) for k in sorted(params)]
    return hashlib.md5("&".join(parts).encode("utf-8")).hexdigest(), secret


OPENER = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
CDN_HEADERS = {"User-Agent": UA, "Accept": "*/*"}


def bt_channels(date_str, epoch_ms):
    payload = {"channelid": "199999", "devid": "1899999", "time": date_str}
    payload["sign"] = generate_sign(payload)
    body = json.dumps({"params": encrypt_params(json.dumps(payload, separators=(",", ":")))},
                      separators=(",", ":")).encode("utf-8")
    header_sign, _ = generate_header_sign(BT_LIST_PATH, epoch_ms)
    req = urllib.request.Request(BT_API_HOST + BT_LIST_PATH, data=body, headers={
        "User-Agent": UA,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "time": str(epoch_ms),
        "sign": header_sign,
        "channelId": "199999",
        "userId": "0",
    })
    try:
        resp = OPENER.open(req, timeout=15)
        code, server_date, raw = resp.status, resp.headers.get("Date", ""), resp.read()
        resp.close()
    except urllib.error.HTTPError as exc:
        code, server_date, raw = exc.code, exc.headers.get("Date", ""), exc.read()
    if code != 200 or not raw:
        return None, server_date
    return json.loads(decrypt_params(raw.decode("utf-8", "ignore").strip())).get("dt"), server_date


def live_url(channel_id):
    now = int(time.time())
    date_str = datetime.fromtimestamp(now, TZ).strftime("%Y%m%d%H%M%S")
    channels, server_date = bt_channels(date_str, now * 1000)
    if not channels and server_date:
        fixed = parsedate_to_datetime(server_date).astimezone(TZ)
        channels, _ = bt_channels(fixed.strftime("%Y%m%d%H%M%S"), int(fixed.timestamp()) * 1000)
    for channel in channels or []:
        if str(channel.get("id")) != str(channel_id):
            continue
        url = str(channel.get("channelUrl") or "").strip()
        if str(channel_id) == "2029":
            return url
        ts = int(time.time() * 1000)
        sign, _ = generate_header_sign(BT_AUTH_PATH, ts)
        sep = "&" if "?" in url else "?"
        return url + sep + "action=TP&sign=" + sign + "&time=" + str(ts) + \
            "&userId=0&channelIdNew=199999"
    raise RuntimeError("未获取到频道 %s 的播放地址" % channel_id)


def fetch_playlist(url):
    resp = OPENER.open(urllib.request.Request(url, headers=CDN_HEADERS), timeout=15)
    final = resp.geturl() or url
    body = resp.read().decode("utf-8", "ignore")
    resp.close()
    stripped = body.strip()
    if stripped.startswith("http"):
        return fetch_playlist(stripped.splitlines()[0].strip())
    out, lines, i = [], stripped.splitlines(), 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXT-X-STREAM-INF"):
            i += 1
            while i < len(lines) and (not lines[i].strip() or lines[i].strip().startswith("#")):
                i += 1
            if i < len(lines):
                return fetch_playlist(urllib.parse.urljoin(final, lines[i].strip()))
        elif line.startswith("#EXTINF"):
            nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
            out += [line, urllib.parse.urljoin(final, nxt)]
            i += 1
        elif line:
            out.append(line)
        i += 1
    return "\n".join(out)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/vnd.apple.mpegurl"):
        body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/live.m3u8":
            if "id" in qs:
                return self.send(200, fetch_playlist(live_url(CHANNELS[qs["id"][0]][0])))
            base = "http://" + self.headers["Host"]
            body = "#EXTM3U\n" + "".join(
                '#EXTINF:-1 tvg-id="%s" group-title="%s",%s\n%s/live.m3u8?id=%s\n'
                % (k, g, n, base, k) for k, (_, n, g) in CHANNELS.items())
            return self.send(200, body)
        self.send(404, "not found", "text/plain; charset=utf-8")


if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8080
    print("百视通直播代理已启动: http://127.0.0.1:%d/live.m3u8" % port, flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
