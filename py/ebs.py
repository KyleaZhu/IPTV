#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EBS 直播本地代理

    python ebs.py               启动，默认 8080
    python ebs.py --port 8080   指定端口

服务接口:
    /live.m3u8          全部频道

原理: 抓取 ebs.co.kr/onair 页面，从内嵌脚本中提取 m3u8 地址并缓存 10 分钟。
"""
import re
import html as html_lib
import sys
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ONAIR_URL = "https://www.ebs.co.kr/onair?channelCodeString={}"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
CACHE_TTL = 600
TIMEOUT = 15

CHANNELS = {
    "tv": "EBS 1",
    "tv2": "EBS 2",
    "ebsu": "EBS KIDS",
    "plus1": "PLUS1",
    "plus2": "PLUS2",
    "ebse": "EBSe",
    "radio": "EBS FM",
    "iradio": "반디 외국어 전문",
}

M3U8_SRC_RE = re.compile(r"""src\s*:\s*['"]([^'"]+?\.m3u8[^'"]*)['"]""")


def extract_m3u8(text):
    if not text:
        return None
    text = html_lib.unescape(text).replace("\\/", "/")
    m = M3U8_SRC_RE.search(text)
    raw = m.group(1) if m else None
    if not raw:
        return None
    raw = raw.strip().replace("\r", "").replace("\n", "")
    if raw.startswith("//"):
        raw = "https:" + raw
    raw = urllib.parse.urljoin("https://www.ebs.co.kr/onair", raw)
    if urllib.parse.urlparse(raw).scheme not in ("http", "https"):
        return None
    return raw


_cache = {}


def live_url(key):
    hit = _cache.get(key)
    if hit and hit["exp"] > time.time():
        return hit["url"]
    try:
        req = urllib.request.Request(ONAIR_URL.format(key), headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.7",
        })
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            html = resp.read().decode("utf-8", "ignore")
        url = extract_m3u8(html)
    except Exception:
        url = None
    if not url:
        return None
    _cache[key] = {"url": url, "exp": time.time() + CACHE_TTL}
    return url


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
                key = qs["id"][0]
                url = live_url(key)
                if not url:
                    return self.send(502, "stream unavailable", "text/plain; charset=utf-8")
                self.send_response(302)
                self.send_header("Location", url)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            base = "http://" + self.headers["Host"]
            body = "#EXTM3U\n" + "".join(
                '#EXTINF:-1 tvg-id="%s" group-title="EBS",%s\n%s/live.m3u8?id=%s\n'
                % (k, n, base, k) for k, n in CHANNELS.items())
            return self.send(200, body)
        self.send(404, "not found", "text/plain; charset=utf-8")


if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8080
    print("EBS 直播代理已启动: http://127.0.0.1:%d/live.m3u8" % port, flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
