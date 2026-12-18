#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
咪咕视频直播本地代理 —— 免登录最高 720P

    python migu.py               启动，默认 8080
    python migu.py --port 8099   指定端口

服务接口:
    /live.m3u8               全部频道
    /playlist.m3u8?id=dfws   单频道

原理: playurl 接口需要 md5 双重签名并携带 Android 端请求头；返回的 m3u8
链接还必须追加 ddCalcu 与 sv=10004&ct=android 参数，否则 CDN 拒绝。
请求该地址后 302 跳转到 hlsz*.miguvideo.com:8080 主列表，再取媒体列表
并把相对分片地址展开为绝对地址。
"""
import hashlib
import json
import random
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API = "https://play.miguvideo.com/playurl/v1/play/playurl"
APP_VERSION = "2600034600"
CHANNEL_ID = "2600034600-99000-201600010010028"
SIGN_SALT = "2cac4f2c6c3346a5b34e085725ef7e33migu"
UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")
TOKEN_TTL = 1500
RETRY_MARGIN = 90

# key: (pID, 名称, 分组)
CHANNELS = {
    # 卫视
    "dfws": ("651632648", "东方卫视", "卫视"),
    "jsws": ("623899368", "江苏卫视", "卫视"),
    "gdws": ("608831231", "广东卫视", "卫视"),
    "bjws": ("630287636", "北京卫视", "卫视"),
    "lnws": ("630291707", "辽宁卫视", "卫视"),
    "hebws": ("962042070", "河北卫视", "卫视"),
    "jxws": ("783847495", "江西卫视", "卫视"),
    "hnws": ("790187291", "河南卫视", "卫视"),
    "sxws": ("738910838", "陕西卫视", "卫视"),
    "dwqws": ("608917627", "大湾区卫视", "卫视"),
    "hubws": ("947472496", "湖北卫视", "卫视"),
    "jlws": ("947472500", "吉林卫视", "卫视"),
    "qhws": ("947472506", "青海卫视", "卫视"),
    "dnws": ("849116810", "东南卫视", "卫视"),
    "haiws": ("947472502", "海南卫视", "卫视"),
    "hxws": ("849119120", "海峡卫视", "卫视"),
    "nlws": ("956904896", "中国农林卫视", "卫视"),
    "btws": ("956923145", "兵团卫视", "卫视"),
    "nxws": ("738910535", "宁夏卫视", "卫视"),
    "cqws": ("738910914", "重庆卫视", "卫视"),
    "ssws": ("961023778", "三沙卫视", "卫视"),
    "hljws": ("738906901", "黑龙江卫视", "卫视"),
    # 央视
    "cctv1": ("608807420", "CCTV1综合", "央视"),
    "cctv2": ("631780532", "CCTV2财经", "央视"),
    "cctv3": ("624878271", "CCTV3综艺", "央视"),
    "cctv4": ("631780421", "CCTV4中文国际", "央视"),
    "cctv5": ("641886683", "CCTV5体育", "央视"),
    "cctv5p": ("641886773", "CCTV5+体育赛事", "央视"),
    "cctv6": ("624878396", "CCTV6电影", "央视"),
    "cctv7": ("673168121", "CCTV7国防军事", "央视"),
    "cctv8": ("624878356", "CCTV8电视剧", "央视"),
    "cctv9": ("673168140", "CCTV9纪录", "央视"),
    "cctv10": ("624878405", "CCTV10科教", "央视"),
    "cctv11": ("667987558", "CCTV11戏曲", "央视"),
    "cctv12": ("673168185", "CCTV12社会与法", "央视"),
    "cctv13": ("608807423", "CCTV13新闻", "央视"),
    "cctv14": ("624878440", "CCTV14少儿", "央视"),
    "cctv15": ("673168223", "CCTV15音乐", "央视"),
    "cctv17": ("673168256", "CCTV17农业农村", "央视"),
    "cctv4eu": ("608807419", "CCTV4欧洲", "央视"),
    "cctv4am": ("608807416", "CCTV4美洲", "央视"),
    "cgtn": ("609017205", "CGTN", "央视"),
    "cgtndoc": ("609006487", "CGTN外语纪录", "央视"),
    "cgtnar": ("609154345", "CGTN阿拉伯语", "央视"),
    "cgtnes": ("609006450", "CGTN西班牙语", "央视"),
    "cgtnfr": ("609006476", "CGTN法语", "央视"),
    "cgtnru": ("609006446", "CGTN俄语", "央视"),
    "oldstory": ("884121956", "老故事", "央视"),
    "discovery": ("624878970", "发现之旅", "央视"),
}

OPENER = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))

API_HEADERS = {
    "User-Agent": UA,
    "Accept": "*/*",
    "AppVersion": APP_VERSION,
    "TerminalId": "android",
    "X-UP-CLIENT-CHANNEL-ID": CHANNEL_ID,
}
CDN_HEADERS = {"User-Agent": UA, "Accept": "*/*"}


def md5(s):
    return hashlib.md5(str(s).encode()).hexdigest()


def api_get(pid, rate_type=3):
    ts = str(int(time.time() * 1000))
    salt = "%06d25" % random.randint(0, 999999)
    sign = md5(md5(ts + pid + APP_VERSION[:8]) + SIGN_SALT + salt[:4])
    query = urllib.parse.urlencode({
        "sign": sign, "rateType": str(rate_type), "contId": pid,
        "timestamp": ts, "salt": salt,
        "flvEnable": "true", "super4k": "true", "h265N": "true",
        "4kvivid": "true", "2Kvivid": "true", "vivid": "2",
    })
    headers = dict(API_HEADERS, ClientId=md5(ts + ":" + str(random.random())))
    req = urllib.request.Request(API + "?" + query, headers=headers)
    return json.loads(OPENER.open(req, timeout=15).read().decode("utf-8"))


def ddcalcu(raw_url, pid):
    if "&puData=" not in raw_url:
        return raw_url
    pu = raw_url.split("&puData=", 1)[1].split("&", 1)[0]
    keys = "cdabyzwxkl"
    day = time.strftime("%Y%m%d")
    out = []
    for i in range(len(pu) // 2):
        out.append(pu[len(pu) - 1 - i])
        out.append(pu[i])
        if i == 1:
            out.append("v")
        elif i == 2:
            out.append(keys[int(day[2])])
        elif i == 3:
            out.append(keys[int(pid[6])])
        elif i == 4:
            out.append("a")
    return raw_url + "&ddCalcu=" + "".join(out) + "&sv=10004&ct=android"


_cache = {}


def live_info(key):
    pid, name, group = CHANNELS[key]
    hit = _cache.get(key)
    if hit and hit["exp"] - time.time() > RETRY_MARGIN:
        return hit
    d = api_get(pid)
    body = d.get("body") or {}
    ui = body.get("urlInfo") or {}
    raw = ui.get("url")
    if d.get("code") != "200" or not raw:
        raise RuntimeError("接口 code=%s rid=%s msg=%s" % (
            d.get("code"), d.get("rid"), d.get("message") or d.get("playCode") or ""))
    row = {
        "id": key, "group": group, "name": name, "pID": pid,
        "url": ddcalcu(raw, pid),
        "raw": raw,
        "exp": time.time() + TOKEN_TTL,
        "rateType": ui.get("rateType"),
        "rateDesc": ui.get("rateDesc"),
        "videoCoding": ui.get("videoCoding"),
    }
    _cache[key] = row
    return row


def live_url(key):
    return live_info(key)["url"]


def fetch_playlist(url, depth=0):
    if depth > 4:
        raise RuntimeError("playlist too deep")
    req = urllib.request.Request(url, headers=CDN_HEADERS)
    resp = OPENER.open(req, timeout=15)
    try:
        final = resp.geturl() or url
        body = resp.read().decode("utf-8", "ignore")
    finally:
        resp.close()
    stripped = body.strip()
    if stripped.startswith("http"):
        return fetch_playlist(stripped.splitlines()[0].strip(), depth + 1)
    out, lines, i = [], stripped.splitlines(), 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXT-X-STREAM-INF"):
            i += 1
            while i < len(lines) and (not lines[i].strip() or lines[i].strip().startswith("#")):
                i += 1
            if i < len(lines):
                return fetch_playlist(urllib.parse.urljoin(final, lines[i].strip()), depth + 1)
        elif line.startswith("#EXTINF"):
            nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
            out += [line, urllib.parse.urljoin(final, nxt)]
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
    try:
        return _check_playlist(fetch_playlist(live_url(key)))
    except Exception:
        _cache.pop(key, None)
        return _check_playlist(fetch_playlist(live_url(key)))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/vnd.apple.mpegurl"):
        body = body.encode("utf-8")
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
        qs = urllib.parse.parse_qs(u.query)
        key = qs.get("id", ["dfws"])[0]
        if u.path == "/live.m3u8":
            base = "http://" + self.headers["Host"]
            body = "#EXTM3U\n" + "".join(
                '#EXTINF:-1 tvg-id="%s" group-title="咪咕-%s",%s\n%s/playlist.m3u8?id=%s\n'
                % (k, g, n, base, k) for k, (_, n, g) in CHANNELS.items())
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
    print("咪咕视频直播代理已启动: http://127.0.0.1:%d/live.m3u8" % port, flush=True)
    Server(("127.0.0.1", port), Handler).serve_forever()
