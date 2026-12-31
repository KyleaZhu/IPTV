#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
看看视频(qukanvideo) 县级台直播本地代理

    python qukan.py               启动，默认 8080
    python qukan.py --port 8099   指定端口

服务接口:
    /live.m3u8               全部频道

原理: 接口 https://www.qukanvideo.com/h5/channel/view/item/AntiTheft/playUrl
需要 POST source=web & liveId=<id> & sign=md5(id."NoFeelings")，并带 origin/referer。
返回的 m3u8 地址每次请求重新取并展开其中的相对切片地址；有的频道列表是
base64 密文，需用 AES-128-ECB(PKCS7) 解密，key 取网页组件 componentSnapshotId。
频道 ID 会下架，表内 ok=实测可播（列表与首切片均校验），idle=当前未开播或线路失效，
列表只输出 ok 频道。
"""
import base64
import hashlib
import json
import re
import ssl
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

QK_API = "https://www.qukanvideo.com/h5/channel/view/item/AntiTheft/playUrl"
QK_SALT = "NoFeelings"
QK_PLAYLIST_KEY = b"QukanAut@DianShi"  # AES-128-ECB key, 来自 H5 播放器配置
QK_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")

# key: [频道ID, 名称, 状态, 分组]
CHANNELS = {
    # —— 江西 ——
    "jdzxwzh": ["1784769813731138", "景德镇新闻综合", "ok", "江西"],
    "jjxwzh": ["1768529286203024", "九江新闻综合", "ok", "江西"],
    "jjgg": ["1776821035295363", "九江公共", "ok", "江西"],
    "jjjy": ["1776821070594049", "九江教育", "ok", "江西"],
    "srxwzh": ["1758679893354090", "上饶新闻综合", "ok", "江西"],
    "srjjly": ["1758679936307088", "上饶经济旅游", "ok", "江西"],
    "gftv": ["1778463699013144", "广丰电视台", "ok", "江西"],
    "ysxwzh": ["1744269699236128", "玉山新闻综合", "ok", "江西"],
    "fcxwzh": ["1753663315049013", "丰城新闻综合", "ok", "江西"],
    "dnzh": ["1762136155495343", "定南综合", "ok", "江西"],
    "xfzh": ["1761874123034214", "信丰综合", "ok", "江西"],
    "rjzh": ["1760408109205119", "瑞金综合", "ok", "江西"],
    "rjgb": ["1764299633763119", "瑞金综合广播", "ok", "江西"],
    "gxxwzh": ["1760926953729140", "赣县新闻综合", "ok", "江西"],
    "wazh": ["1779865659163098", "万安综合", "ok", "江西"],
    "sczh": ["1779777834106237", "遂川综合", "ok", "江西"],
    "ndzh": ["1775696284668325", "宁都综合", "ok", "江西"],
    "pxxwzh": ["1767680696432348", "萍乡新闻综合", "ok", "江西"],
    "tgyt": ["1742531118997158", "铜鼓一套", "idle", "江西"],
    "nkzh": ["1758525653004384", "南康综合", "ok", "江西"],
    "jgszh": ["1743498103845328", "井冈山综合", "idle", "江西"],
    "pzzh": ["1740970999257207", "彭泽综合", "idle", "江西"],
    "sytv": ["1761893154602099", "上犹综合", "idle", "江西"],
    # —— 浙江 ——
    "qjzh": ["1700720505174325", "衢江综合", "ok", "浙江"],
    "csxwzh": ["1621306190044902", "常山新闻综合", "ok", "浙江"],
    "jsxwzh": ["1623117710666335", "江山新闻综合", "ok", "浙江"],
    "dyxwzh": ["1681113308206040", "东阳新闻综合", "idle", "浙江"],
    "dyyssh": ["1681113292195007", "东阳影视生活", "idle", "浙江"],
    "xsxwzh": ["1702360350551252", "象山新闻综合", "idle", "浙江"],
    "cnxwzh": ["1690277040164280", "苍南新闻综合", "idle", "浙江"],
    "dtzh": ["1688012459764188", "洞头综合", "idle", "浙江"],
    "wzraxwzh": ["1681269183807252", "温州瑞安新闻综合", "idle", "浙江"],
    "lqxwzh": ["1687165190567216", "龙泉新闻综合", "idle", "浙江"],
    "syxwzh": ["1681962980724316", "松阳新闻综合", "idle", "浙江"],
    "qttv": ["1692755062081192", "青田电视台", "idle", "浙江"],
    "sctv": ["1708426592499070", "遂昌电视台", "idle", "浙江"],
    "jntv": ["1644806967279134", "景宁电视台", "idle", "浙江"],
    "lyxwzh": ["1703570877483349", "龙游新闻综合", "idle", "浙江"],
    "jxxwzh": ["1675942165226154", "嘉兴新闻综合", "idle", "浙江"],
    "jxwhys": ["1675149625220101", "嘉兴文化影视", "idle", "浙江"],
    "jxgg": ["1675149601192103", "嘉兴公共", "idle", "浙江"],
    "zsxwzh": ["1699001836208185", "舟山新闻综合", "idle", "浙江"],
    "zsgg": ["1699002430299200", "舟山公共", "idle", "浙江"],
    "wyxwzh": ["1707437639053211", "武义新闻综合", "ok", "浙江"],
    "kqxwzh": ["1640945211435051", "柯桥新闻综合", "ok", "浙江"],
    "cxtv": ["1689126294179076", "长兴电视台", "ok", "浙江"],
    "yhxwzh": ["1728627049847070", "玉环新闻综合", "ok", "浙江"],
    "qytv": ["1733812606413392", "庆元电视台", "ok", "浙江"],
    "pttv": ["1679466742638079", "普陀电视台", "idle", "浙江"],
    "szxwzh": ["1626935015913208", "嵊州新闻综合", "idle", "浙江"],
    "pyylsh": ["1653968365110354", "平阳娱乐生活", "idle", "浙江"],
    "yjxwzh": ["1683366786327093", "永嘉新闻综合", "idle", "浙江"],
    "paxwzh": ["1722331404917192", "磐安新闻综合", "idle", "浙江"],
    "pawhsh": ["1722333472632211", "磐安文化生活", "idle", "浙江"],
    "ykxwzh": ["1625061424267104", "永康新闻综合", "idle", "浙江"],
    "ykhxpd": ["1625062755227231", "永康华溪频道", "idle", "浙江"],
    # —— 宁夏 ——
    "ycsh": ["1667883987087179", "银川生活", "idle", "宁夏"],
    "ycgg": ["1667883943560053", "银川公共", "idle", "宁夏"],
    "ycwt": ["1667884025738071", "银川文体", "idle", "宁夏"],
    # —— 河北 ——
    "cdlhzh": ["1665982268869106", "承德隆化综合", "idle", "河北"],
    # —— 湖南 ——
    "xntv": ["1668150678653241", "永州新田电视台", "idle", "湖南"],
    # —— 新疆 ——
    "altzh": ["1704380285590041", "阿勒泰汉语综合", "idle", "新疆"],
    "althk": ["1704380366011045", "阿勒泰哈萨克语综合", "idle", "新疆"],
    # —— 广西 ——
    "bszh": ["1741009694237289", "百色综合频道", "idle", "广西"],
}

OPENER = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
CDN_HEADERS = {"User-Agent": QK_UA, "Accept": "*/*"}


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


def aes_decrypt(data, key):
    rk = _expand_key(key)
    return b"".join(_decrypt_block(data[i:i + 16], rk) for i in range(0, len(data), 16))


def decrypt_playlist(text):
    raw = base64.b64decode(re.sub(r"\s+", "", text))
    plain = aes_decrypt(raw, QK_PLAYLIST_KEY)
    pad = plain[-1]
    if not (1 <= pad <= 16 and plain[-pad:] == bytes([pad]) * pad):
        raise RuntimeError("playlist decrypt failed")
    out = plain[:-pad].decode("utf-8")
    if not out.startswith("#EXTM3U"):
        raise RuntimeError("playlist decrypt failed")
    return out


def live_url(live_id):
    body = urllib.parse.urlencode({
        "source": "web",
        "liveId": live_id,
        "sign": hashlib.md5((live_id + QK_SALT).encode()).hexdigest(),
    }).encode("utf-8")
    req = urllib.request.Request(QK_API, data=body, headers={
        "origin": "https://www.qukanvideo.com",
        "referer": "https://www.qukanvideo.com/cloud/h5/" + live_id,
        "user-agent": QK_UA,
        "accept": "application/json, text/plain, */*",
    })
    with OPENER.open(req, timeout=15) as resp:
        value = json.loads(resp.read().decode("utf-8", "ignore"))
    v = value.get("value") or {}
    url = str(v.get("url") or "").strip()
    if value.get("code") != 0 or not url or int(v.get("playState") or 0) != 0:
        raise RuntimeError("接口未返回播放地址: code=%s playState=%s" % (
            value.get("code"), v.get("playState")))
    return url


def fetch_playlist(url):
    resp = OPENER.open(urllib.request.Request(url, headers=CDN_HEADERS), timeout=15)
    final = resp.geturl() or url
    body = resp.read().decode("utf-8", "ignore")
    resp.close()
    stripped = body.strip()
    if stripped.startswith("http"):
        return fetch_playlist(stripped.splitlines()[0].strip())
    if not stripped.startswith("#"):
        stripped = decrypt_playlist(stripped)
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
                '#EXTINF:-1 tvg-id="%s" group-title="看看-%s",%s\n%s/live.m3u8?id=%s\n'
                % (k, g, n, base, k) for k, (_, n, st, g) in CHANNELS.items() if st == "ok")
            return self.send(200, body)
        self.send(404, "not found", "text/plain; charset=utf-8")


if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8080
    print("看看视频直播代理已启动: http://127.0.0.1:%d/live.m3u8" % port, flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
