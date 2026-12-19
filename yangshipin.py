#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
央视频 APP 直播本地代理 —— 免登录 1080P，共 61 个频道：央视 21 + CGTN 6 + 卫视 32 + CETV-1/国学
另含 24 个频道的「蓝光菁彩声」：H.264 1080P + AV3A 音轨

    python yangshipin_app.py               启动，默认 8090
    python yangshipin_app.py --port 8099   指定端口

服务接口:
    /live.m3u8               全部频道，含菁彩声频道
    /playlist.m3u8?id=cctv1  单频道

原理: 复现 APP 的 cKey 签名，把平台号、时间戳、guid、频道号等字段拼成二进制包，
先做一次 TEA 加密生成 guard，再整包做 TEA 加密并异或得到 cKey；带着 cKey、
flowid、fntick 请求 bkliveinfo.ysp.cctv.cn 的播放信息接口拿到 1080P 播放地址。
CDN 对同一个播放地址限制请求次数，超了直接 403，所以本地代理每次取 m3u8 或分片
都重新签一个 cKey 换新地址；分片地址只认频道号和分片名，用新地址的 vkey 即可取。
接口是否下发蓝光菁彩声档由请求里的 spvcode 设备解码能力决定，只有声明支持 HEVC
4K 解码后，formats 里才会多出 fn=sfhd 的蓝光菁彩声档，style=4 acode=16，以及
fn=audio 的菁彩声纯音频档，acode=16。取 sfhd 得到 1920x1080 H.264 视频加
stream_type 0xd5、注册描述符 av3a 的 Audio Vivid 音频流，流里没有普通 AAC 轨，
需要支持 AV3A 解码的播放器才有声音。
"""
import base64
import json
import os
import struct
import sys
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API = "https://bkliveinfo.ysp.cctv.cn/"
DEFN = "fhd"
UA = "qqlive"

# key: (名称, 分组, cnlid, pid)
CHANNELS = {
    "cctv1": ("CCTV1", "央视频-CCTV", "2024078201", "600001859"),
    "cctv2": ("CCTV2", "央视频-CCTV", "2024075401", "600001800"),
    "cctv3": ("CCTV3", "央视频-CCTV", "2024068501", "600001801"),
    "cctv4": ("CCTV4", "央视频-CCTV", "2029797101", "600001814"),
    "cctv5": ("CCTV5", "央视频-CCTV", "2024078401", "600001818"),
    "cctv5plus": ("CCTV5+", "央视频-CCTV", "2024078001", "600001817"),
    "cctv6": ("CCTV6", "央视频-CCTV", "2030868901", "600001802"),
    "cctv7": ("CCTV7", "央视频-CCTV", "2024072001", "600004092"),
    "cctv8": ("CCTV8", "央视频-CCTV", "2029793001", "600001803"),
    "cctv9": ("CCTV9", "央视频-CCTV", "2024078601", "600004078"),
    "cctv10": ("CCTV10", "央视频-CCTV", "2024078701", "600001805"),
    "cctv11": ("CCTV11", "央视频-CCTV", "2027248701", "600001806"),
    "cctv12": ("CCTV12", "央视频-CCTV", "2027248801", "600001807"),
    "cctv13": ("CCTV13", "央视频-CCTV", "2029797201", "600001811"),
    "cctv14": ("CCTV14", "央视频-CCTV", "2027248901", "600001809"),
    "cctv15": ("CCTV15", "央视频-CCTV", "2027249001", "600001815"),
    "cctv16hd": ("CCTV16-HD", "央视频-CCTV", "2027249101", "600098637"),
    "cctv16-4k": ("CCTV16(4K）", "央视频-CCTV", "2027249301", "600099502"),
    "cctv17": ("CCTV17", "央视频-CCTV", "2027249401", "600001810"),
    "cctv4k": ("CCTV4K", "央视频-CCTV", "2029810301", "600002264"),
    "cctv8k": ("CCTV8K", "央视频-CCTV", "2026774101", "600156816"),
    "cgtn": ("CGTN", "央视频-CGTN", "2024181701", "600014550"),
    "cgtn-fr": ("CGTN法语频道", "央视频-CGTN", "2024181801", "600084704"),
    "cgtn-ru": ("CGTN俄语频道", "央视频-CGTN", "2024181901", "600084758"),
    "cgtn-ar": ("CGTN阿拉伯语频道", "央视频-CGTN", "2024182001", "600084782"),
    "cgtn-es": ("CGTN西班牙语频道", "央视频-CGTN", "2024182101", "600084744"),
    "cgtn-doc": ("CGTN外语纪录频道", "央视频-CGTN", "2024182301", "600084781"),
    "bjws": ("北京卫视", "央视频-卫视", "2024052703", "600002309"),
    "jsws": ("江苏卫视", "央视频-卫视", "2024171103", "600002521"),
    "dfws": ("东方卫视", "央视频-卫视", "2024054503", "600002483"),
    "zjws": ("浙江卫视", "央视频-卫视", "2024054703", "600002520"),
    "hnws": ("湖南卫视", "央视频-卫视", "2024054803", "600002475"),
    "hbws": ("湖北卫视", "央视频-卫视", "2024171203", "600002508"),
    "gdws": ("广东卫视", "央视频-卫视", "2024060903", "600002485"),
    "gxws": ("广西卫视", "央视频-卫视", "2024060703", "600002509"),
    "hljws": ("黑龙江卫视", "央视频-卫视", "2029797003", "600002498"),
    "hainanws": ("海南卫视", "央视频-卫视", "2024055603", "600002506"),
    "cqws": ("重庆卫视", "央视频-卫视", "2024061103", "600002531"),
    "szws": ("深圳卫视", "央视频-卫视", "2024061303", "600002481"),
    "scws": ("四川卫视", "央视频-卫视", "2024061403", "600002516"),
    "henanws": ("河南卫视", "央视频-卫视", "2029797303", "600002525"),
    "dnws": ("东南卫视", "央视频-卫视", "2024061503", "600002484"),
    "gzws": ("贵州卫视", "央视频-卫视", "2024061603", "600002490"),
    "jxws": ("江西卫视", "央视频-卫视", "2024061703", "600002503"),
    "lnws": ("辽宁卫视", "央视频-卫视", "2024171303", "600002505"),
    "ahws": ("安徽卫视", "央视频-卫视", "2024171403", "600002532"),
    "hebws": ("河北卫视", "央视频-卫视", "2024171503", "600002493"),
    "sdws": ("山东卫视", "央视频-卫视", "2029787903", "600002513"),
    "tjws": ("天津卫视", "央视频-卫视", "2019927003", "600152137"),
    "jlws": ("吉林卫视", "央视频-卫视", "2025561503", "600190405"),
    "saxws": ("陕西卫视", "央视频-卫视", "2029795103", "600190400"),
    "nxws": ("宁夏卫视", "央视频-卫视", "2025608503", "600190737"),
    "nmgws": ("内蒙古卫视", "央视频-卫视", "2025561203", "600190401"),
    "ynws": ("云南卫视", "央视频-卫视", "2025561303", "600190402"),
    "shanxiws": ("山西卫视", "央视频-卫视", "2025560803", "600190407"),
    "gsws": ("甘肃卫视", "央视频-卫视", "2025561703", "600190408"),
    "qhws": ("青海卫视", "央视频-卫视", "2025559103", "600190406"),
    "xizangws": ("西藏卫视", "央视频-卫视", "2025558003", "600190403"),
    "xjws": ("新疆卫视", "央视频-卫视", "2050898603", "600152138"),
    "cetv1": ("CETV-1", "央视频-其他", "2022823801", "600171827"),
    "guoxue": ("国学频道", "央视频-其他", "2029360403", "600213139"),
}

# 蓝光菁彩声：央视 1~17 + CGTN 6 个语种
VIVID = {
    "cctv1-sfhd": ("CCTV1 蓝光菁彩声", "央视频-菁彩声", "2024078201", "600001859"),
    "cctv2-sfhd": ("CCTV2 蓝光菁彩声", "央视频-菁彩声", "2024075401", "600001800"),
    "cctv3-sfhd": ("CCTV3 蓝光菁彩声", "央视频-菁彩声", "2024068501", "600001801"),
    "cctv4-sfhd": ("CCTV4 蓝光菁彩声", "央视频-菁彩声", "2029797101", "600001814"),
    "cctv5-sfhd": ("CCTV5 蓝光菁彩声", "央视频-菁彩声", "2024078401", "600001818"),
    "cctv5plus-sfhd": ("CCTV5+ 蓝光菁彩声", "央视频-菁彩声", "2024078001", "600001817"),
    "cctv6-sfhd": ("CCTV6 蓝光菁彩声", "央视频-菁彩声", "2030868901", "600001802"),
    "cctv7-sfhd": ("CCTV7 蓝光菁彩声", "央视频-菁彩声", "2024072001", "600004092"),
    "cctv8-sfhd": ("CCTV8 蓝光菁彩声", "央视频-菁彩声", "2029793001", "600001803"),
    "cctv9-sfhd": ("CCTV9 蓝光菁彩声", "央视频-菁彩声", "2024078601", "600004078"),
    "cctv10-sfhd": ("CCTV10 蓝光菁彩声", "央视频-菁彩声", "2024078701", "600001805"),
    "cctv11-sfhd": ("CCTV11 蓝光菁彩声", "央视频-菁彩声", "2027248701", "600001806"),
    "cctv12-sfhd": ("CCTV12 蓝光菁彩声", "央视频-菁彩声", "2027248801", "600001807"),
    "cctv13-sfhd": ("CCTV13 蓝光菁彩声", "央视频-菁彩声", "2029797201", "600001811"),
    "cctv14-sfhd": ("CCTV14 蓝光菁彩声", "央视频-菁彩声", "2027248901", "600001809"),
    "cctv15-sfhd": ("CCTV15 蓝光菁彩声", "央视频-菁彩声", "2027249001", "600001815"),
    "cctv16hd-sfhd": ("CCTV16-HD 蓝光菁彩声", "央视频-菁彩声", "2027249101", "600098637"),
    "cctv17-sfhd": ("CCTV17 蓝光菁彩声", "央视频-菁彩声", "2027249401", "600001810"),
    "cgtn-sfhd": ("CGTN 蓝光菁彩声", "央视频-菁彩声", "2024181701", "600014550"),
    "cgtn-fr-sfhd": ("CGTN法语 蓝光菁彩声", "央视频-菁彩声", "2024181801", "600084704"),
    "cgtn-ru-sfhd": ("CGTN俄语 蓝光菁彩声", "央视频-菁彩声", "2024181901", "600084758"),
    "cgtn-ar-sfhd": ("CGTN阿语 蓝光菁彩声", "央视频-菁彩声", "2024182001", "600084782"),
    "cgtn-es-sfhd": ("CGTN西语 蓝光菁彩声", "央视频-菁彩声", "2024182101", "600084744"),
    "cgtn-doc-sfhd": ("CGTN纪录 蓝光菁彩声", "央视频-菁彩声", "2024182301", "600084781"),
}
CHANNELS.update(VIVID)
# defn：普通频道用 fhd，菁彩声频道用 sfhd
DEFN_BY_KEY = {k: "sfhd" for k in VIVID}
# 设备解码能力：声明 AVC 1080P60 + HEVC 2160P60
SPVCODE = base64.b64encode(b"1(30:1080,60:1080);2(30:2160,60:2160)").decode()

PLATFORM = 4330403
APPVER = "V8.22.1035.3031"
TEA_KEY = bytes.fromhex("59b2f7cf725ef43c34fdd7c123411ed3")
GUARD_KEY = bytes.fromhex("110DBEC10C23E7D2E56A1CAD6914EF1B")
XOR_KEY = bytes([132, 46, 237, 8, 240, 102, 230, 234, 72, 180, 202, 169, 145, 237, 111, 243])
GUARD_XOR = bytes([179, 201, 83, 160, 105, 19, 173, 77])


def _u32(v):
    return v & 0xFFFFFFFF


def _tea_block(block, key):
    y, z = struct.unpack(">2I", block)
    k = struct.unpack(">4I", key)
    s = 0
    for _ in range(16):
        s = _u32(s + 2654435769)
        y = _u32(y + (_u32(_u32(z << 4) + k[0]) ^ _u32(z + s) ^ _u32((z >> 5) + k[1])))
        z = _u32(z + (_u32(_u32(y << 4) + k[2]) ^ _u32(y + s) ^ _u32((y >> 5) + k[3])))
    return struct.pack(">2I", y, z)


def _checksum(buf):
    v = 0
    for b in buf:
        v = (131 * v + b) & 0x7FFFFFFF
    return v


def _tea_packet(data, key):
    pad = (8 - (len(data) + 10) % 8) % 8
    plain = bytes([os.urandom(1)[0] & 248 | pad]) + os.urandom(pad) + os.urandom(2) + data + bytes(7)
    out, prev_plain, prev_cipher = b"", bytes(8), bytes(8)
    for off in range(0, len(plain), 8):
        mixed = bytes(a ^ b for a, b in zip(plain[off:off + 8], prev_cipher))
        enc = _tea_block(mixed, key)
        cipher = bytes(a ^ b for a, b in zip(enc, prev_plain))
        out += cipher
        prev_plain, prev_cipher = mixed, cipher
    return out


def _lp(s):
    d = s.encode() if isinstance(s, str) else s
    return struct.pack(">H", len(d)) + d


def make_ckey(cnlid):
    ts = int(time.time())
    guid = uuid.uuid4().hex
    tail = lambda v: str(v)[-5:] if len(str(v)) >= 5 else ""
    body = struct.pack(">I", ts) + _lp(tail(guid)) + _lp("null") + _lp("null") + _lp("-1")
    plain = _lp(body)
    guard = _tea_packet(plain, GUARD_KEY) + struct.pack(">I", _checksum(plain))
    guard = bytes(a ^ GUARD_XOR[i & 7] for i, a in enumerate(guard)).hex().upper()
    uid = os.urandom(4).hex().upper()
    pkt = (bytes.fromhex("0000004200000004000004d2") + struct.pack(">I", PLATFORM) + struct.pack(">I", 0)
           + struct.pack(">I", ts) + _lp("dcgh") + _lp("_zj1A5Gh6QYcxWjIUGos2w==") + _lp(APPVER)
           + _lp(cnlid) + _lp(guid) + struct.pack(">I", 1) + struct.pack(">I", 1) + _lp(uid)
           + _lp("nil") + _lp("57eab0c4-2c58-44c6-8ae9-dd2757525dc5") + _lp("nil") + _lp("v0.1.000")
           + _lp("com.cctv.yangshipin.app.iphone") + _lp(str(PLATFORM)) + _lp("ex_json_bus")
           + _lp("ex_json_vs") + _lp(guard))
    pkt = bytearray(struct.pack(">H", len(pkt)) + pkt)
    pkt[18:22] = struct.pack(">I", _checksum(bytes(pkt)))
    enc = _tea_packet(bytes(pkt), TEA_KEY) + struct.pack(">I", _checksum(bytes(pkt)))
    enc = bytes(a ^ XOR_KEY[i & 15] for i, a in enumerate(enc))
    ckey = base64.b64encode(enc).decode().replace("+", "_").replace("/", "-").rstrip("=")
    return {"cKey": "--01" + ckey, "guid": guid, "ts": ts,
            "flowId": "%s_%d" % (uuid.uuid4().hex.upper(), PLATFORM)}


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def playurl(cnlid, pid, defn=DEFN):
    t = make_ckey(cnlid)
    q = {"atime": "120", "livepid": pid, "cnlid": cnlid, "appVer": APPVER, "app_version": "300090",
         "caplv": "1", "cmd": "2", "defn": defn, "device": "iPhone", "encryptVer": "4.2",
         "getpreviewinfo": "0", "hevclv": "0", "lang": "zh-Hans_CN", "livequeue": "0",
         "logintype": "1", "nettype": "1", "newnettype": "1", "newplatform": str(PLATFORM),
         "platform": str(PLATFORM), "sdtfrom": "v3021", "spacode": "23", "spaudio": "1",
         "spdemuxer": "6", "spdrm": "2", "spdynamicrange": "1", "spflv": "1", "spflvaudio": "1",
         "sphdrfps": "60", "sphttps": "1", "spvcode": SPVCODE,
         "spvideo": "4", "stream": "1", "system": "1", "sysver": "ios18.2.1", "uhd_flag": "0",
         "cKey": t["cKey"], "guid": t["guid"], "fntick": str(t["ts"]), "flowid": t["flowId"],
         "playbacktime": "0"}
    req = urllib.request.Request(API + "?" + urllib.parse.urlencode(q),
                                 headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        j = json.loads(r.read().decode("utf-8", "ignore"))
    if j.get("iretcode") != 0:
        raise RuntimeError(j.get("errinfo"))
    return j["playurl"]


def fetch_playlist(key, host):
    _, _, cnlid, pid = CHANNELS[key]
    defn = DEFN_BY_KEY.get(key, DEFN)
    for _ in range(6):
        try:
            text = _get(playurl(cnlid, pid, defn)).decode("utf-8", "ignore")
            break
        except Exception:
            continue
    else:
        raise RuntimeError("playlist failed")
    lines = []
    for line in text.splitlines():
        s = line.strip()
        lines.append("http://%s/seg/%s/%s" % (host, key, s) if s.split("?", 1)[0].endswith(".ts") else line)
    return "\n".join(lines) + "\n"


def fetch_segment(key, seg):
    _, _, cnlid, pid = CHANNELS[key]
    defn = DEFN_BY_KEY.get(key, DEFN)
    for _ in range(6):
        try:
            u = urllib.parse.urlsplit(playurl(cnlid, pid, defn))
            return _get("https://%s%s/%s" % (u.netloc, u.path.rsplit("/", 1)[0], seg))
        except Exception:
            continue
    raise RuntimeError("segment failed")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/vnd.apple.mpegurl"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        key = urllib.parse.parse_qs(u.query).get("id", ["cctv1"])[0]
        if u.path == "/live.m3u8":
            base = "http://" + self.headers["Host"]
            body = "#EXTM3U\n" + "".join(
                '#EXTINF:-1 tvg-id="%s" group-title="%s",%s\n%s/playlist.m3u8?id=%s\n'
                % (k, g, n, base, k) for k, (n, g, _, _) in CHANNELS.items())
            return self.send(200, body)
        if u.path == "/playlist.m3u8":
            try:
                return self.send(200, fetch_playlist(key, self.headers["Host"]))
            except Exception:
                return self.send(502, "# failed\n")
        if u.path.startswith("/seg/"):
            _, _, k, name = u.path.split("/", 3)
            if u.query:
                name += "?" + u.query
            try:
                return self.send(200, fetch_segment(k, name), "video/mp2t")
            except Exception:
                return self.send(502, b"", "video/mp2t")
        self.send(404, "not found", "text/plain; charset=utf-8")


if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8090
    print("央视频直播代理已启动: http://127.0.0.1:%d/live.m3u8" % port, flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
