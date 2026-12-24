"""今视频(江西广播电视台)APP 直播代理（直连版，无 /seg 分片转发）

用法:
    python jinshipin_noseg.py               启动，默认 8080
    python jinshipin_noseg.py --port 8099   指定端口

服务接口:
    /live.m3u8               全部频道（9 个省级 + 11 个地市）
    /live.m3u8?id=<key>      单频道（返回的切片地址直接指向 CDN）

原理: 走 APP 官方接口链路——
    1. 设备登记 POST /api/auth/visitor
    2. 依次调用 /api/init/config、/api/init/advertise/open、/api/tv/channel/page 激活
    3. GET /api/media/report?device=<id> 取 base64+XOR(0x6e) 的 aeskey-iv-appkey
    4. 按 APP 签名规则调 /api/media/auth，AES-128-CBC 解密 data 得到 token
    5. 播放地址 = 频道 playUrl + ?t=<t>&d=<device>&token=<uuid>
同一设备每次调 /api/media/auth 会让旧 token 失效，所以全表只签发一次并复用；
本脚本在内存里缓存 token，每次请求播放列表时若超过 30 分钟或上游 403 就重签，
返回的切片地址直接指向 CDN。
"""
import base64
import hashlib
import json
import secrets
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = "https://app.jxgdw.com"
APP_VERSION = "6.3.5"
UA_API = (
    "Mozilla/5.0 (Linux; Android 15; V2203A Build/V417IR; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/110.0.5481.154 "
    "Safari/537.36/tvcVersion6.3.5"
)
UA_PLAYER = "2.32.0.00474"
AUTHINFO_FALLBACK = "09609302926b4b22-9ae424dd50d14e68-5610800a013e4512"
TOKEN_TTL = 30 * 60  # token 主动刷新间隔(秒)，过期/403 时也会被动刷新

# (短 id, APP 频道 id, 备用名称)
PROVINCE = [
    ("jxtv1", 87, "江西卫视"),
    ("jxtv1_4k", 177, "卫视超高清"),
    ("jxtv2", 86, "都市频道"),
    ("jxtv3", 153, "经济生活频道"),
    ("jxtv5", 83, "公共·农业频道"),
    ("jxtv6", 82, "少儿频道"),
    ("jxtv7", 81, "新闻频道"),
    ("jxtv8", 112, "移动电视频道"),
    ("tcpd", 78, "陶瓷频道"),
]
CITY = [
    ("nc", 173, "南昌新闻综合频道"),
    ("jj", 174, "九江新闻综合频道"),
    ("sr", 169, "上饶新闻综合频道"),
    ("fz", 171, "抚州综合频道"),
    ("yc", 175, "宜春综合频道"),
    ("ja", 168, "吉安综合频道"),
    ("gz", 172, "赣州新闻综合频道"),
    ("jdz", 166, "景德镇新闻综合频道"),
    ("px", 165, "萍乡新闻综合频道"),
    ("xy", 170, "新余新闻综合频道"),
    ("yt", 167, "鹰潭综合频道"),
]

OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))


def _request(url, headers=None, data=None, method=None, timeout=15):
    req = urllib.request.Request(url, headers=headers or {}, data=data, method=method)
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _api_headers(device_id):
    return {
        "appVersion": APP_VERSION,
        "channelType": "jinshipin",
        "os": "Android",
        "device": device_id,
        "User-Agent": "okhttp/4.9.2",
    }


def register_visitor(device_id):
    body = json.dumps({"protocolType": [1, 2], "appVersion": APP_VERSION}).encode("utf-8")
    headers = {
        "appversion": APP_VERSION,
        "channeltype": "jinshipin",
        "os": "Android",
        "device": device_id,
        "content-type": "application/json; charset=UTF-8",
        "user-agent": "okhttp/4.9.2",
    }
    st, resp = _request(BASE + "/api/auth/visitor", headers, body, "POST")
    if st != 200:
        raise RuntimeError("visitor HTTP %s: %s" % (st, resp[:200]))


def activate_device(device_id):
    headers = _api_headers(device_id)
    paths = [
        "/api/init/config",
        "/api/init/advertise/open",
        "/api/tv/channel/page?pageSize=100&source=0&type=0&pageNum=1",
    ]
    for path in paths:
        st, body = _request(BASE + path, headers)
        if st != 200:
            raise RuntimeError("activate %s HTTP %s: %s" % (path, st, body[:200]))


def get_device():
    """每次启动生成一个新设备（不落地）：登记 + 激活后仅在内存中使用。"""
    dev = secrets.token_hex(20).upper()
    register_visitor(dev)
    activate_device(dev)
    return dev


def fetch_authinfo(device_id):
    """GET /api/media/report 拿到 base64+XOR(0x6e) 的 aeskey-iv-appkey。"""
    st, body = _request(BASE + "/api/media/report?device=" + device_id, _api_headers(device_id))
    try:
        j = json.loads(body.decode("utf-8"))
        return bytes(c ^ 110 for c in base64.b64decode(j["result"])).decode()
    except Exception:
        return AUTHINFO_FALLBACK


def fetch_channel(channel_id, device_id):
    st, body = _request("%s/api/tv/channel/%d" % (BASE, channel_id), _api_headers(device_id))
    if st != 200:
        raise RuntimeError("channel %s HTTP %s" % (channel_id, st))
    return json.loads(body.decode("utf-8"))["result"]


def fetch_media_token(authinfo, device_id):
    """调一次 /api/media/auth，返回 (t, d, uuid)。"""
    parts = authinfo.split("-")
    key, iv, appkey = parts[0], parts[1], parts[2]
    ms = int(time.time() * 1000)
    sec = ms // 1000
    token = hashlib.md5(("com.sobey.cloud.view.jiangxiandroidjxntv" + str(ms)).encode()).hexdigest()
    params = {
        "type": "android",
        "t": str(sec),
        "time": str(ms),
        "token": token,
        "device_id": device_id,
        "app_version": APP_VERSION,
        "siteid": "10001",
    }
    qs = "".join("%s=%s&" % (k, params[k]) for k in sorted(params))
    params["sign"] = hashlib.md5(
        (qs + "appkey=" + appkey + "&timestamp=" + str(sec)).encode()).hexdigest()
    url = BASE + "/api/media/auth?" + urllib.parse.urlencode(sorted(params.items()))
    st, body = _request(url, {"User-Agent": UA_API})
    if st != 200:
        raise RuntimeError("media/auth HTTP %s: %s" % (st, body[:200]))
    j = json.loads(body.decode("utf-8"))
    # 用纯 Python 的 AES-128-CBC 解密 data 字段，避免依赖 pycryptodome
    pt = _aes_cbc_decrypt(key.encode(), iv.encode(), base64.b64decode(j["data"]))
    pt = pt[:-pt[-1]]
    uuid = json.loads(pt.decode("utf-8"))["token"]
    return str(j["t"]), str(j["d"]), uuid


# ---- 纯 Python AES-128 解密（CBC + PKCS7）----
_SBOX = [0x63, 0x7c, 0x77, 0x7b, 0xf2, 0x6b, 0x6f, 0xc5, 0x30, 0x01, 0x67, 0x2b, 0xfe, 0xd7, 0xab, 0x76,
         0xca, 0x82, 0xc9, 0x7d, 0xfa, 0x59, 0x47, 0xf0, 0xad, 0xd4, 0xa2, 0xaf, 0x9c, 0xa4, 0x72, 0xc0,
         0xb7, 0xfd, 0x93, 0x26, 0x36, 0x3f, 0xf7, 0xcc, 0x34, 0xa5, 0xe5, 0xf1, 0x71, 0xd8, 0x31, 0x15,
         0x04, 0xc7, 0x23, 0xc3, 0x18, 0x96, 0x05, 0x9a, 0x07, 0x12, 0x80, 0xe2, 0xeb, 0x27, 0xb2, 0x75,
         0x09, 0x83, 0x2c, 0x1a, 0x1b, 0x6e, 0x5a, 0xa0, 0x52, 0x3b, 0xd6, 0xb3, 0x29, 0xe3, 0x2f, 0x84,
         0x53, 0xd1, 0x00, 0xed, 0x20, 0xfc, 0xb1, 0x5b, 0x6a, 0xcb, 0xbe, 0x39, 0x4a, 0x4c, 0x58, 0xcf,
         0xd0, 0xef, 0xaa, 0xfb, 0x43, 0x4d, 0x33, 0x85, 0x45, 0xf9, 0x02, 0x7f, 0x50, 0x3c, 0x9f, 0xa8,
         0x51, 0xa3, 0x40, 0x8f, 0x92, 0x9d, 0x38, 0xf5, 0xbc, 0xb6, 0xda, 0x21, 0x10, 0xff, 0xf3, 0xd2,
         0xcd, 0x0c, 0x13, 0xec, 0x5f, 0x97, 0x44, 0x17, 0xc4, 0xa7, 0x7e, 0x3d, 0x64, 0x5d, 0x19, 0x73,
         0x60, 0x81, 0x4f, 0xdc, 0x22, 0x2a, 0x90, 0x88, 0x46, 0xee, 0xb8, 0x14, 0xde, 0x5e, 0x0b, 0xdb,
         0xe0, 0x32, 0x3a, 0x0a, 0x49, 0x06, 0x24, 0x5c, 0xc2, 0xd3, 0xac, 0x62, 0x91, 0x95, 0xe4, 0x79,
         0xe7, 0xc8, 0x37, 0x6d, 0x8d, 0xd5, 0x4e, 0xa9, 0x6c, 0x56, 0xf4, 0xea, 0x65, 0x7a, 0xae, 0x08,
         0xba, 0x78, 0x25, 0x2e, 0x1c, 0xa6, 0xb4, 0xc6, 0xe8, 0xdd, 0x74, 0x1f, 0x4b, 0xbd, 0x8b, 0x8a,
         0x70, 0x3e, 0xb5, 0x66, 0x48, 0x03, 0xf6, 0x0e, 0x61, 0x35, 0x57, 0xb9, 0x86, 0xc1, 0x1d, 0x9e,
         0xe1, 0xf8, 0x98, 0x11, 0x69, 0xd9, 0x8e, 0x94, 0x9b, 0x1e, 0x87, 0xe9, 0xce, 0x55, 0x28, 0xdf,
         0x8c, 0xa1, 0x89, 0x0d, 0xbf, 0xe6, 0x42, 0x68, 0x41, 0x99, 0x2d, 0x0f, 0xb0, 0x54, 0xbb, 0x16]
_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i
_RCON = [0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36]
_XTIME = [((i << 1) ^ 0x1b) & 0xff if i & 0x80 else i << 1 for i in range(256)]


def _gmul(a, b):
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        a = _XTIME[a]
        b >>= 1
    return p


def _aes128_expand(key):
    w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = [_SBOX[t[1]] ^ _RCON[i // 4], _SBOX[t[2]], _SBOX[t[3]], _SBOX[t[0]]]
        w.append([w[i - 4][j] ^ t[j] for j in range(4)])
    return [sum(w[i:i + 4], []) for i in range(0, 44, 4)]


def _aes128_decrypt_block(block, rkeys):
    s = list(block)
    rk = rkeys[10]
    for i in range(16):
        s[i] ^= rk[i]
    for r in range(9, -1, -1):
        # InvShiftRows
        s = [s[0], s[13], s[10], s[7], s[4], s[1], s[14], s[11],
             s[8], s[5], s[2], s[15], s[12], s[9], s[6], s[3]]
        s = [_INV_SBOX[x] for x in s]
        rk = rkeys[r]
        s = [s[i] ^ rk[i] for i in range(16)]
        if r:
            # InvMixColumns
            n = s[:]
            for c in range(4):
                a0, a1, a2, a3 = n[4 * c:4 * c + 4]
                s[4 * c] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
                s[4 * c + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
                s[4 * c + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
                s[4 * c + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
    return bytes(s)


def _aes_cbc_decrypt(key, iv, data):
    rkeys = _aes128_expand(key)
    out = []
    prev = iv
    for i in range(0, len(data), 16):
        block = data[i:i + 16]
        dec = _aes128_decrypt_block(block, rkeys)
        out.append(bytes(a ^ b for a, b in zip(dec, prev)))
        prev = block
    return b"".join(out)


class TokenManager:
    def __init__(self, authinfo, device_id):
        self.authinfo = authinfo
        self.device_id = device_id
        self.lock = threading.Lock()
        self.t = self.d = self.token = None
        self.issued_at = 0.0

    def get(self, force=False, since=0.0):
        with self.lock:
            fresh = self.token is not None and time.time() - self.issued_at < TOKEN_TTL
            if force:
                # 同一次失败后并发进来的线程：别的线程已刷新过就直接复用
                if self.token is not None and self.issued_at >= since:
                    return self.t, self.d, self.token
            elif fresh:
                return self.t, self.d, self.token
            t, d, uuid = fetch_media_token(self.authinfo, self.device_id)
            self.t, self.d, self.token = t, d, uuid
            self.issued_at = time.time()
            return self.t, self.d, self.token


def build_live_url(base_url, auth_type, t, d, token):
    if str(auth_type) == "0":
        return base_url
    sep = "&" if "?" in base_url else "?"
    return base_url + sep + urllib.parse.urlencode({"t": t, "d": d, "token": token})


def fetch_playlist(info, tokens):
    """取频道 m3u8，把切片相对路径拼成 CDN 绝对地址直接返回。失败返回 (status, None)。"""
    start = time.time()
    for attempt in (0, 1):
        t, d, tok = tokens.get(force=(attempt == 1), since=start)
        url = build_live_url(info["playUrl"], info.get("authType", 1), t, d, tok)
        req = urllib.request.Request(url, headers={"User-Agent": UA_PLAYER, "Accept": "*/*"})
        try:
            with OPENER.open(req, timeout=15) as resp:
                final = resp.geturl() or url
                text = resp.read().decode("utf-8", "ignore")
            break
        except urllib.error.HTTPError as e:
            if e.code == 403 and attempt == 0:
                continue
            return e.code, None
        except Exception:
            return 502, None

    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            out.append(line)
        else:
            out.append(urllib.parse.urljoin(final, line))
    return 200, "\n".join(out) + "\n"


class State:
    device = ""
    authinfo = ""
    tokens = None
    channels = []      # [(key, cid, name, group, detail), ...]
    channel_map = {}   # key -> info dict


def load_state():
    State.device = get_device()
    State.authinfo = fetch_authinfo(State.device)
    State.tokens = TokenManager(State.authinfo, State.device)
    State.channels = []
    State.channel_map = {}
    groups = [("今视频-江西广电", PROVINCE), ("今视频-江西地市", CITY)]
    for group, items in groups:
        for key, cid, fallback in items:
            try:
                detail = fetch_channel(cid, State.device)
            except Exception as e:
                print("频道 %s(%d) 获取失败，已跳过: %s" % (fallback, cid, e), flush=True)
                continue
            name = detail.get("channelName") or fallback
            info = {"key": key, "cid": cid, "name": name, "group": group, "detail": detail,
                    "playUrl": detail["playUrl"], "authType": detail.get("authType", 1)}
            State.channels.append(info)
            State.channel_map[key] = info
    if not State.channels:
        raise RuntimeError("未获取到任何频道")
    State.tokens.get()  # 启动时先签发一次 token


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/vnd.apple.mpegurl"):
        body = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/live.m3u8":
            key = qs.get("id", [""])[0]
            base = "http://" + (self.headers.get("Host") or "127.0.0.1")
            if key:
                info = State.channel_map.get(key)
                if not info:
                    return self.send(404, "unknown channel\n", "text/plain")
                code, body = fetch_playlist(info, State.tokens)
                if body is None:
                    return self.send(502, "upstream error %s\n" % code, "text/plain")
                return self.send(200, body)
            body = "#EXTM3U\n" + "".join(
                '#EXTINF:-1 tvg-id="%s" group-title="%s",%s\n%s/live.m3u8?id=%s\n'
                % (info["key"], info["group"], info["name"], base, info["key"])
                for info in State.channels)
            return self.send(200, body)
        self.send(404, "not found\n", "text/plain")


if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8080
    load_state()
    print("今视频直播代理已启动: http://127.0.0.1:%d/live.m3u8" % port, flush=True)
    print("设备: %s  频道: %d" % (State.device, len(State.channels)), flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
