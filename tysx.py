#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
天翼超高清直播本地代理 —— https://h5.nty.tv189.com

    python tysx.py                启动，默认 8080
    python tysx.py --port 8099    指定端口

服务接口:
    /live.m3u8              全部频道
    /playlist.m3u8?id=dfws  单频道

原理: 读取脚本开头 C_T_ID 作为登录 Cookie 调 authPlayLive 接口，请求参数
需按 H5 规则签名，用 cltrid、cltts 与 cltkey 三个参数校验；返回 4 小时
有效的签名 playUrl，缓存到过期前自动重签。
"""
import hashlib
import json
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 登录 Cookie
C_T_ID = ""

HOST = "https://h5.nty.tv189.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
PLAY_API = "/bff/apis/content/authPlayLive"
TTL_MARGIN = 300

# key: (liveId, 名称, 分组)
CHANNELS = {
    "dfws": ("C8000000000000000001754380362525", "东方卫视", "卫视"),
    "jsws": ("C8000000000000000001790212088901", "江苏卫视", "卫视"),
    "gdws": ("C8000000000000000001754382496477", "广东卫视", "卫视"),
    "hnws": ("C8000000000000000001754380868025", "河南卫视", "卫视"),
    "hubws": ("C8000000000000000001754380989934", "湖北卫视", "卫视"),
    "jxws": ("C8000000000000000001754383257913", "江西卫视", "卫视"),
    "sxws": ("C8000000000000000001754382639960", "陕西卫视", "卫视"),
    "jlws": ("C8000000000000000001754383091606", "吉林卫视", "卫视"),
    "qhws": ("C8000000000000000001754381308207", "青海卫视", "卫视"),
    "haiws": ("C8000000000000000001754380537190", "海南卫视", "卫视"),
    "btws": ("C8000000000000000001754380727137", "兵团卫视", "卫视"),
    "xzws": ("C8000000000000000001754382053831", "西藏卫视", "卫视"),
    "xjws": ("C8000000000000000001754381800614", "新疆卫视", "卫视"),
    "dnws": ("C8000000000000000001754380013696", "东南卫视", "卫视"),
    "hxws": ("C8000000000000000001754379224528", "海峡卫视", "卫视"),
    "nxws": ("C8000000000000000001756971678508", "宁夏卫视", "卫视"),
    "lnws": ("C8000000000000000001756971970875", "辽宁卫视", "卫视"),
    "cqws": ("C8000000000000000001764834058579", "重庆卫视", "卫视"),
    "hljws": ("C8000000000000000001790212485739", "黑龙江卫视", "卫视"),
    "lb24": ("C8000000000000000001658200465881", "24h轮播", "轮播"),
    "cqjc": ("C8000000000000000001586755568202", "传奇剧场", "轮播"),
    "rxjs": ("C8000000000000000001586755334304", "热血剧场", "轮播"),
    "wxyy": ("C8000000000000000001681195984396", "往昔影院", "轮播"),
    "hjcd": ("C8000000000000000001681196041195", "怀旧经典", "轮播"),
    "fyt": ("C8000000000000000001659935357556", "放映厅", "轮播"),
    "hsjd": ("C8000000000000000001681368925801", "红色经典", "轮播"),
    "dkmdm": ("C8000000000000000001658992595677", "大咖面对面", "轮播"),
    "cetv1": ("C8000000000000000001754901397069", "CETV1", "教育"),
    "cetv2": ("C8000000000000000001754901854135", "CETV2", "教育"),
    "cetv4": ("C8000000000000000001754901970533", "CETV4", "教育"),
    "shxwzh": ("C8000000000000000001764833313189", "新闻综合", "生活"),
}

OPENER = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
API_HEADERS = {"User-Agent": UA, "Accept": "application/json, text/plain, */*",
               "Origin": HOST, "Referer": HOST + "/cgq/"}
CDN_HEADERS = {"User-Agent": UA, "Accept": "*/*", "Referer": HOST + "/"}


def signed_url(path, params=None):
    cltrid = str(uuid.uuid4())
    cltts = time.strftime("%Y%m%d%H%M%S")
    data = dict(params or {})
    data["cltrid"] = cltrid
    qs = urllib.parse.urlencode(sorted(data.items()))
    cltkey = hashlib.md5((qs + "&cltts=" + cltts + "&").encode("utf-8")).hexdigest()
    data.update(cltts=cltts, cltkey=cltkey)
    return HOST + path + "?" + urllib.parse.urlencode(data)


def _open(req):
    return OPENER.open(req, timeout=15)


def auth_play(live_id):
    headers = dict(API_HEADERS, Cookie="c_t_id=" + C_T_ID)
    resp = _open(urllib.request.Request(signed_url(PLAY_API, {"contentId": live_id}), headers=headers))
    j = json.loads(resp.read().decode("utf-8", "ignore"))
    resp.close()
    if j.get("code") != 0:
        raise RuntimeError("authPlayLive code=%s msg=%s" % (j.get("code"), j.get("msg")))
    videos = ((j.get("info") or {}).get("videoInfo") or {}).get("videos") or []
    best = next((v for v in videos if v.get("quality") == "PAD-D"), videos[0] if videos else None)
    url = (best or {}).get("playUrl") or ""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    return url, int(q["t"][0], 16)


_cache = {}


def live_url(key):
    row = _cache.get(key)
    if row and row[1] - time.time() > TTL_MARGIN:
        return row[0]
    url, exp = auth_play(CHANNELS[key][0])
    _cache[key] = (url, exp)
    return url


def fetch_playlist(url):
    resp = _open(urllib.request.Request(url, headers=CDN_HEADERS))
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
        key = qs.get("id", ["dfws"])[0]
        if u.path == "/live.m3u8":
            base = "http://" + self.headers["Host"]
            body = "#EXTM3U\n" + "".join(
                '#EXTINF:-1 tvg-id="%s" group-title="天翼-%s",%s\n%s/playlist.m3u8?id=%s\n'
                % (k, g, n, base, k) for k, (_, n, g) in CHANNELS.items())
            return self.send(200, body)
        if u.path == "/playlist.m3u8":
            return self.send(200, fetch_playlist(live_url(key)))
        self.send(404, "not found", "text/plain; charset=utf-8")


if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8080
    print("天翼超高清直播代理已启动: http://127.0.0.1:%d/live.m3u8" % port, flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
