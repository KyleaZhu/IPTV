#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
看看新闻(上海台)直播本地代理 —— https://live.kankanews.com/huikan

    python kankannews.py               启动，默认 8080
    python kankannews.py --port 8099   指定端口

服务接口:
    /live.m3u8              全部频道
    /playlist.m3u8?id=wxty  单频道

原理: 接口请求需双重 md5 签名，先按参数名排序拼接并追加密钥做一次 md5，
再把结果做一次 md5；live_address 由服务端私钥加密，用同一把公钥做 RSA
幂运算还原。接口请求与 CDN 拉流都必须带 360 浏览器 UA。
"""
import base64
import hashlib
import json
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_BASE = "https://kapi.kankanews.com"
API_SECRET = "28c8edde3d61a0411511d3b1866f0636"
API_VERSION = "2.48.1"
UA = ("Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/116.0.5845.97 Safari/537.36 SE 2.X MetaSr 1.0")
MUUID = "abcdefghijklmnopqrstu"

CHANNELS = {
    "dfws": (1, "东方卫视"),
    "shxwzh": (2, "新闻综合"),
    "shds": (4, "都市频道"),
    "dycj": (5, "第一财经"),
    "hhxd": (9, "哈哈炫动"),
    "wxty": (10, "五星体育"),
    "mdy": (11, "魔都眼"),
    "jsrw": (12, "新纪实"),
}

PUB_N = int("cfe61ccf516e5115e136c414f5111077847648568b67fea6ad5a181cd5e6687f"
            "4f6a2a312514de8d99ae3ad590301a95f869ecca3fc01d8785898f8bb63b9e3109"
            "70edc33291a993b6a0d664b8d985d956bc90b82211000073161cf0981337eb9040"
            "da6c7a9e27fe8d6c02b4c9a28648175ec4b52a928170dc27bc838f9adcef", 16)

CDN_HEADERS = {"User-Agent": UA, "Accept": "*/*", "Referer": "https://live.kankanews.com/"}


def api_get(path, params):
    ts = int(time.time())
    nonce = "".join(random.choices("0123456789abcdef", k=8))
    merged = dict(params)
    merged.update({"Api-Version": "v1", "nonce": nonce, "platform": "pc",
                   "timestamp": ts, "version": API_VERSION})
    raw = "".join("%s=%s&" % (k, merged[k]) for k in sorted(merged))
    sign = hashlib.md5(hashlib.md5((raw + API_SECRET).encode()).hexdigest().encode()).hexdigest()
    headers = {"Api-Version": "v1", "Nonce": nonce, "M-Uuid": MUUID, "Platform": "pc",
               "Version": API_VERSION, "Timestamp": str(ts), "Sign": sign,
               "Referer": "https://live.kankanews.com/", "User-Agent": UA}
    url = API_BASE + path + "?" + urllib.parse.urlencode(params)
    return json.loads(urllib.request.urlopen(
        urllib.request.Request(url, headers=headers), timeout=15).read())


def rsa_restore(cipher_b64):
    raw = base64.b64decode(cipher_b64)
    out = b"".join(pow(int.from_bytes(raw[i:i + 128], "big"), 65537, PUB_N)
                   .to_bytes(128, "big") for i in range(0, len(raw) - 127, 128))
    out = re.sub(rb"\x00\x01\xff+\x00", b"", out)
    return bytes(b for b in out if 32 <= b < 127).decode()


def expires(url):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    times = [int(v[0]) if v[0].isdigit() else int(v[0], 16)
             for k in ("volcTime", "txTime", "wsTime") if (v := q.get(k))]
    tok = (q.get("token") or [""])[0]
    if tok.count(".") >= 2:
        p = tok.split(".")[1]
        times.append(int(json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))["exp"]))
    return min(times) if times else int(time.time()) + 300


def find_address(cid):
    res = api_get("/content/app/tv/channel/detail", {"channel_id": cid})["result"]
    return res.get("live_address") or res.get("shift_address")


_cache = {}


def live_url(cid):
    url, exp = _cache.get(cid, (None, 0))
    if url and exp - time.time() > 90:
        return url
    url = rsa_restore(find_address(cid))
    _cache[cid] = (url, expires(url))
    return url


def fetch_playlist(url, depth=0):
    if depth > 4:
        raise RuntimeError("playlist too deep")
    body = urllib.request.urlopen(
        urllib.request.Request(url, headers=CDN_HEADERS), timeout=15).read().decode()
    out, lines, i = [], body.splitlines(), 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXT-X-STREAM-INF"):
            i += 1
            while i < len(lines) and (not lines[i].strip() or lines[i].startswith("#")):
                i += 1
            if i < len(lines):
                return fetch_playlist(urllib.parse.urljoin(url, lines[i].strip()), depth + 1)
        elif line.startswith("#EXTINF"):
            out += [line, urllib.parse.urljoin(url, lines[i + 1].strip())]
            i += 1
        elif line:
            out.append(line)
        i += 1
    return "\n".join(out)


def _check_playlist(txt):
    if not txt.startswith("#EXTM3U") or "#EXTINF" not in txt:
        raise RuntimeError("unexpected playlist: %r" % txt[:80])
    return txt


def playlist(key):
    cid = CHANNELS[key][0]
    try:
        return _check_playlist(fetch_playlist(live_url(cid)))
    except Exception:
        _cache.pop(cid, None)
        return _check_playlist(fetch_playlist(live_url(cid)))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/vnd.apple.mpegurl"):
        body = body.encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        key = urllib.parse.parse_qs(u.query).get("id", ["wxty"])[0]
        if u.path == "/live.m3u8":
            base = "http://" + self.headers["Host"]
            body = "#EXTM3U\n" + "".join(
                '#EXTINF:-1 tvg-id="%s" group-title="上海频道",%s\n%s/playlist.m3u8?id=%s\n'
                % (n, n, base, k) for k, (_, n) in CHANNELS.items())
            return self.send(200, body)
        if key not in CHANNELS:
            return self.send(404, "unknown id", "text/plain; charset=utf-8")
        if u.path == "/playlist.m3u8":
            try:
                body = playlist(key)
            except Exception as e:
                return self.send(502, "upstream error: %s" % e, "text/plain; charset=utf-8")
            return self.send(200, body)
        self.send(404, "not found", "text/plain; charset=utf-8")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8080
    print("服务已启动: http://127.0.0.1:%d/live.m3u8" % port)
    Server(("127.0.0.1", port), Handler).serve_forever()
