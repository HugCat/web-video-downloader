# -*- coding: utf-8 -*-
"""
通用网页视频识别与批量下载工具
- 调用本地 Lightpanda 浏览器渲染并导出 HTML
- 从 HTML 中识别视频链接（video/source/a/data-*、内联 JSON、裸 URL）
- 列表勾选后批量下载：统一输出 MP4，文件名取网页标题
- 扫描时探测封面与时长，界面实时预览
仅用于下载你有权访问的公开内容。
"""
import os
import re
import sys
import json
import queue
import ssl
import shutil
import hashlib
import threading
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
import urllib.request
import urllib.error
import html as htmlmod

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from PIL import Image, ImageDraw, ImageFont, ImageTk
try:
    import imageio_ffmpeg
except ImportError:
    imageio_ffmpeg = None
try:
    from Crypto.Cipher import AES
    HAS_AES = True
except ImportError:
    HAS_AES = False
try:
    import ffdl_parser as FFDL
    HAS_FFDL = True
except ImportError:
    FFDL = None
    HAS_FFDL = False

# 这类站点的 TLS 证书常常过期/自签，跳过校验（与 Lightpanda 的
# --insecure-disable-tls-host-verification 行为一致）
SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

APP_TITLE = "网页识别下载器(v1.3.5 测试版)"
# 站点 JS PoW 通关后获得的 Cookie，按 host 保存，供后续 m3u8/key 请求复用
POW_COOKIES = {}
# 记录最近一次页面抓取的最终 URL（站群 301 轮换域名时用于 Referer / 来源链接）
LAST_FETCH_INFO = {}
SCAN_WORKERS = 3                # 网址识别并发数（3 个网址同步分析）
THUMB_MAX = (380, 440)          # 封面缩略图最大尺寸
COVER_FIT = (400, 460)          # 界面预览框上限（显示时按此比例缩放，支持放大旧缓存）
THUMB_DIRNAME = "thumbs"        # 缩略图缓存目录

VIDEO_EXT = (".mp4", ".m4v", ".webm", ".mkv", ".avi", ".mov", ".flv",
             ".wmv", ".mpg", ".mpeg", ".ts", ".m3u8")
# 性能关键（实测旧写法 26 秒 → 新写法 0.13 秒，200 倍）：
#   1) 必须以 http(s):// 开头；可选前缀 (?:https?:)?// 会在超长行(78万字符)上
#      对每个 // 尝试两条分支 → 灾难性回溯。相对路径交给专门的正则处理。
#   2) 字符类排除引号/反斜杠/空格/尖括号。
_URL_EXT = r"mp4|m4v|webm|mkv|avi|mov|flv|wmv|mpg|mpeg|ts|m3u8"
VIDEO_RE = re.compile(
    r'''https?://[^"'\x27\\ <>]+?\.(?:%s)(?:\?[^"'\x27\\ <>]*)?''' % _URL_EXT,
    re.IGNORECASE,
)
ABS_VIDEO_RE = VIDEO_RE
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122 Safari/537.36"


def browser_headers(target="", referer="", page_mode=False):
    """浏览器风格请求头。部分 CDN 校验 Origin/Sec-Fetch，只有 UA+Referer 会 403。
    page_mode=True 时使用页面导航头（海角/站群 CloudFront 边缘会区分导航与资源请求）。
    """
    origin = ""
    try:
        rp = urlparse(referer or "")
        tp = urlparse(target or "")
        if rp.scheme and rp.netloc:
            origin = f"{rp.scheme}://{rp.netloc}"
        same = bool(rp.netloc and tp.netloc and rp.netloc == tp.netloc)
    except Exception:
        same = False
    headers = {
        "User-Agent": UA,
        "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                   "image/avif,image/webp,*/*;q=0.8") if page_mode else "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Sec-Fetch-Dest": "document" if page_mode else "empty",
        "Sec-Fetch-Mode": "navigate" if page_mode else "cors",
        "Sec-Fetch-Site": "none" if page_mode else ("same-origin" if same else "cross-site"),
    }
    if page_mode:
        headers["Upgrade-Insecure-Requests"] = "1"
        headers["Connection"] = "close"
    if referer:
        headers["Referer"] = referer
    if origin and not page_mode:
        headers["Origin"] = origin
    # 复用站点 JS PoW 通关后获得的 Cookie（按 host 精确/子域匹配）
    ck = _pow_cookie_for(target)
    if ck:
        headers["Cookie"] = ck
    return headers


def _pow_cookie_for(target):
    """按 host 取已保存的 PoW Cookie，不影响第三方 CDN。"""
    if not POW_COOKIES or not target:
        return ""
    try:
        host = (urlparse(target).netloc or "").lower().split(":")[0]
    except Exception:
        return ""
    if not host:
        return ""
    for domain, cookie in list(POW_COOKIES.items()):
        if host == domain or host.endswith("." + domain):
            return cookie
    return ""


# --noconsole 打包后，子进程若不隐藏控制台，Windows 会为每个 ffmpeg/lightpanda
# 进程弹一个黑框并一闪而过。统一用 CREATE_NO_WINDOW 抑制。
NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def app_dir():
    """EXE 运行时返回所在目录；源码运行时返回脚本目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def find_lightpanda():
    base = app_dir()
    candidates = [
        os.path.join(base, "lightpanda.exe"),
        os.path.join(base, "lightpanda-portable-windows-x64", "lightpanda.exe"),
        os.path.join(base, "Lightpanda", "lightpanda-portable-windows-x64", "lightpanda.exe"),
        r"D:\GITHUB\Lightpanda\lightpanda-portable-windows-x64\lightpanda.exe",
        r"D:\GITHUB\Lightpanda\lightpanda.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def find_ffmpeg():
    """优先用工具目录旁的 ffmpeg.exe，其次 imageio-ffmpeg 内置，最后 PATH。"""
    base = app_dir()
    for c in (os.path.join(base, "ffmpeg.exe"),
              os.path.join(base, "ffmpeg", "bin", "ffmpeg.exe")):
        if os.path.isfile(c):
            return c
    if imageio_ffmpeg:
        try:
            p = imageio_ffmpeg.get_ffmpeg_exe()
            if p and os.path.isfile(p):
                return p
        except Exception:
            pass
    return None


def thumbs_dir():
    d = os.path.join(app_dir(), THUMB_DIRNAME)
    os.makedirs(d, exist_ok=True)
    return d


# 仅保存上次选择的下载目录（不恢复 v1.2.0 已移除的其他设置项）
SETTINGS_NAME = "settings.json"


def settings_path():
    return os.path.join(app_dir(), SETTINGS_NAME)


def load_download_dir():
    """读取上次保存的下载目录；无配置、损坏或目录不存在时返回空字符串。"""
    try:
        p = settings_path()
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                saved = data.get("outdir")
                if isinstance(saved, str) and saved.strip():
                    norm = os.path.normpath(saved.strip())
                    if os.path.isabs(norm) and os.path.isdir(norm):
                        return norm
    except Exception:
        pass
    return ""


def _load_settings():
    try:
        p = settings_path()
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_settings(patch):
    """增量保存 settings.json（保留其他字段）；写失败不影响主流程。"""
    try:
        data = _load_settings()
        data.update(patch)
        tmp = settings_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, settings_path())
    except Exception:
        pass


def save_download_dir(path):
    """保存下载目录；写失败不影响主流程。"""
    try:
        raw = str(path).strip()
        if not raw:
            return
        _save_settings({"outdir": os.path.normpath(raw)})
    except Exception:
        pass


def load_proxy_setting():
    """读取用户显式设置的代理地址；未设置或无效时返回空字符串。"""
    val = _load_settings().get("proxy")
    if isinstance(val, str) and val.strip():
        val = val.strip()
        if "://" not in val:
            val = "http://" + val
        if re.match(r"^https?://[^/\s:]+(:\d+)?/?$", val, re.I):
            return val
    return ""


def save_proxy_setting(url):
    """保存/清除自定义代理地址。"""
    _save_settings({"proxy": str(url or "").strip()})


# ---------------- 通用 JS Packer/eval 静态解码 ----------------
# 很多站点把播放地址写成 Dean Edwards Packer 形式：
#   eval(function(p,a,c,k,e,d){...}('...',16,16,'k1|k2|...'.split('|'),0,{}))
# 这里只做静态解码（不执行任何 JS），支持多层嵌套、base36 与 base-a 两种
# token 编码，可还原被混淆的 m3u8/mp4 地址供下面的识别逻辑使用。
_PACKER_FN_RE = re.compile(r"\bfunction\s*\(\s*p\s*,\s*a\s*,\s*c\s*,\s*k\s*,\s*e\s*,\s*d\s*\)\s*\{")


def _b36(n):
    if n == 0:
        return "0"
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = []
    while n:
        n, r = divmod(n, 36)
        out.append(chars[r])
    return "".join(reversed(out))


def _packer_token(n, a):
    """模拟 Packer 的 e(c)：a<=36 时与 base36 一致，a>36 时高位字符加 29。"""
    if a <= 1:
        return _b36(n)
    prefix = "" if n < a else _packer_token(n // a, a)
    r = n % a
    return prefix + (chr(r + 29) if r > 35 else _b36(r))


def _js_unescape(s):
    out = []
    i = 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s):
            n = s[i + 1]
            if n == "x" and i + 3 < len(s):
                try:
                    out.append(chr(int(s[i + 2:i + 4], 16)))
                    i += 4
                    continue
                except ValueError:
                    pass
            if n == "u" and i + 5 < len(s):
                try:
                    out.append(chr(int(s[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            out.append({"n": "\n", "r": "\r", "t": "\t", "b": "\b",
                        "f": "\f", "v": "\v", "0": "\0"}.get(n, n))
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _js_string(s):
    """解析 JS 单/双引号字符串字面量，返回未转义后的内容。"""
    s = s.strip()
    if len(s) < 2 or s[0] not in "\"'":
        return None
    q = s[0]
    buf = []
    i = 1
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s):
            n = s[i + 1]
            if n in "xu" and i + (4 if n == "x" else 6) <= len(s):
                width = 4 if n == "x" else 6
                buf.append(s[i:i + width])
                i += width
                continue
            buf.append(s[i:i + 2])
            i += 2
            continue
        if c == q:
            break
        buf.append(c)
        i += 1
    return _js_unescape("".join(buf))


def _js_block_end(s, start, open_ch, close_ch):
    """括号/花括号配对，跳过字符串字面量中的括号。"""
    depth = 0
    quote = None
    i = start
    while i < len(s):
        c = s[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        else:
            if c in "\"'":
                quote = c
            elif c == open_ch:
                depth += 1
            elif c == close_ch:
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return -1


def _split_top_args(s):
    parts = []
    depth = 0
    quote = None
    buf = []
    i = 0
    while i < len(s):
        c = s[i]
        if quote:
            buf.append(c)
            if c == "\\" and i + 1 < len(s):
                buf.append(s[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
        else:
            if c in "\"'":
                quote = c
                buf.append(c)
            elif c in "([{":
                depth += 1
                buf.append(c)
            elif c in ")]}":
                depth -= 1
                buf.append(c)
            elif c == "," and depth == 0:
                parts.append("".join(buf))
                buf = []
            else:
                buf.append(c)
        i += 1
    if buf:
        parts.append("".join(buf))
    return parts


def _decode_packer_at(s, m):
    body_start = s.find("{", m.start())
    if body_start == -1:
        return None
    body_end = _js_block_end(s, body_start, "{", "}")
    if body_end == -1:
        return None
    body = s[body_start + 1:body_end]
    pos = body_end + 1
    while pos < len(s) and s[pos].isspace():
        pos += 1
    if pos >= len(s) or s[pos] != "(":
        return None
    args_end = _js_block_end(s, pos, "(", ")")
    if args_end == -1:
        return None
    args = _split_top_args(s[pos + 1:args_end])
    if len(args) < 4:
        return None
    payload = _js_string(args[0])
    if payload is None:
        return None
    try:
        a = int(args[1].strip(), 10)
        c = int(args[2].strip(), 10)
    except ValueError:
        return None
    if not (1 <= a <= 20000 and 1 <= c <= 20000):
        return None
    k_expr = args[3].strip()
    if ".split(" in k_expr:
        k_str = _js_string(k_expr[:k_expr.index(".split(")])
        if k_str is None:
            return None
        k = k_str.split("|")
    elif k_expr.startswith("["):
        try:
            k = json.loads(k_expr)
        except Exception:
            return None
    else:
        return None
    # 简版 Packer 用 c.toString(36)；标准版可能用 base-a + 高位字符偏移
    simple = ("toString(36)" in body and "parseInt" not in body
              and "fromCharCode" not in body)
    table = {}
    for idx, val in enumerate(k[:c]):
        if val:
            table[(_b36(idx) if simple else _packer_token(idx, a))] = val
    return re.sub(r"\b\w+\b", lambda mm: table.get(mm.group(0), mm.group(0)), payload)


def unpack_js_packers(html, max_layers=5):
    """静态解码 HTML 中的 eval-Packer 块，返回去重后的各层解码文本。"""
    if not _PACKER_FN_RE.search(html):
        return []
    seen = set()
    out = []
    queue = [html]
    for _ in range(max_layers):
        nxt = []
        for text in queue:
            for m in _PACKER_FN_RE.finditer(text):
                try:
                    decoded = _decode_packer_at(text, m)
                except Exception:
                    continue
                if decoded and decoded != text and len(decoded) < 2_000_000 and decoded not in seen:
                    seen.add(decoded)
                    out.append(decoded)
                    nxt.append(decoded)
        queue = nxt
        if not queue:
            break
    return out


# ---------------- HTML 解析 / 视频识别 ----------------

class VideoHTMLParser(HTMLParser):
    ATTRS = ("src", "href", "data-src", "data-video", "data-url", "data-m3u8", "playurl")
    JSON_ATTRS = ("data-config", "data-config-json", "data-player", "data-aplayer", "data-dplayer")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found = []
        self.json_blobs = []

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        typ = (d.get("type") or "").lower()
        for a in self.ATTRS:
            v = d.get(a)
            if not v:
                continue
            low = v.lower().split("?")[0]
            if low.endswith(VIDEO_EXT) or "video" in typ or "mpegurl" in typ:
                self.found.append(v)
        for a in self.JSON_ATTRS:
            v = d.get(a)
            if v and ("m3u8" in v.lower() or ".mp4" in v.lower() or '"video"' in v.lower()):
                self.json_blobs.append(v)


# 播放器配置里表示"备用/转码流"的 key。同一视频常有 video + video_h265 两条流，
# 它们 hash 不同但内容相同，必须排除备用流，否则一个视频会被识别成两条。
BACKUP_STREAM_RE = re.compile(r"h265|hevc|backup|备用|低清|low", re.I)
URL_KEYS = ("url", "src", "playurl", "video_url", "file")


def walk_json_for_videos(obj, out, excluded=None, backup=False):
    """递归收集视频 URL；h265/hevc 等备用流放入 excluded 而非 out。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            child_backup = backup or bool(BACKUP_STREAM_RE.search(kl))
            if isinstance(v, str):
                if kl in URL_KEYS and is_video_url(v):
                    if child_backup and excluded is not None:
                        excluded.append(v)
                    else:
                        out.append(v)
            else:
                walk_json_for_videos(v, out, excluded, child_backup)
    elif isinstance(obj, list):
        for it in obj:
            walk_json_for_videos(it, out, excluded, backup)


def is_video_url(url):
    return urlparse(url).path.lower().endswith(VIDEO_EXT)


def extract_videos(html, base_url):
    """从 HTML 提取视频 URL，返回去重后的列表（已排除 h265/hevc 备用流）。

    除明文 HTML/JSON 外，还会静态解码 eval-Packer 混淆块；这类站点把真实
    播放地址藏在字符串字典里，单纯正则会识别为 0 个视频。
    """
    out = []
    excluded = []          # 备用流 URL（清洗后的形式）
    raw_main = []          # 播放器 JSON 里的主流 URL（清洗后）
    raw_from_attrs = []    # 标签属性里的 URL

    def clean(u):
        for _ in range(3):
            new = htmlmod.unescape(u)
            if new == u:
                break
            u = new
        u = u.strip().replace("\\/", "/").replace("\\u002F", "/")
        for boundary in ("&quot;", '"', "'", "<", "\\", "}", ",", " "):
            pos = u.find(boundary)
            if pos != -1:
                u = u[:pos]
        return u.rstrip("&?,")

    def add_cleaned(u):
        """u 已是 clean() 后的字符串。"""
        if not u or u in excluded or any(x and x in u for x in excluded):
            return
        if u.startswith("//"):
            u = "https:" + u
        elif not re.match(r"^https?://", u, re.I):
            u = urljoin(base_url, u)
        if is_video_url(u) and u not in out:
            out.append(u)

    def add(u):
        if u:
            add_cleaned(clean(u))

    # 原始 HTML + 所有静态解码层（嵌套 Packer 逐层展开）
    layers = [html]
    try:
        layers.extend(unpack_js_packers(html))
    except Exception:
        pass

    for text in layers:
        parser = VideoHTMLParser()
        try:
            parser.feed(text)
        except Exception:
            pass
        for u in parser.found:
            raw_from_attrs.append(clean(u))
        # 先解析所有播放器 JSON：主流进 raw_main，h265/hevc 备用流进 excluded
        for blob in parser.json_blobs:
            cleaned = htmlmod.unescape(blob).replace("\\/", "/").replace("\\u002F", "/")
            try:
                cfg = json.loads(cleaned)
                found, backup = [], []
                walk_json_for_videos(cfg, found, excluded=backup)
                raw_main.extend(clean(u) for u in found)
                excluded.extend(clean(u) for u in backup)
            except Exception:
                for m in ABS_VIDEO_RE.findall(cleaned):
                    raw_main.append(clean(m))
        excluded = [x for x in excluded if x]
        # 统一加入：主流优先，其次标签属性，最后正则兜底；全部经过备用流过滤
        for u in raw_main:
            add_cleaned(u)
        for u in raw_from_attrs:
            add_cleaned(u)
        for m in VIDEO_RE.findall(text):
            add(m)
        for m in re.findall(r"""["']([^"'\s]+?\.(?:mp4|m4v|webm|mkv|avi|mov|flv|ts|m3u8)(?:\?[^"'\s]*)?)["']""", text, re.I):
            add(m)
        if "\\u002F" in text or "\\/" in text:
            decoded = text.replace("\\u002F", "/").replace("\\/", "/")
            for m in ABS_VIDEO_RE.findall(decoded):
                add(m)
    return out


# ---------------- 分辨率识别与同源多档合并（v1.3.0） ----------------
RES_IN_PATH_RE = re.compile(r"(?:^|[/\-_.])(360|480|540|720|1080|1440|2160)p(?:[/\-_.]|$)", re.I)
MASTER_NAME_RE = re.compile(r"(?:^|[/\-_])(?:playlist|index|master)\.m3u8(?:\?|$)", re.I)


def url_resolution(url):
    """从 URL 路径识别清晰度标签（如 '1080p'）；不能判断返回 ''。"""
    m = RES_IN_PATH_RE.search(urlparse(url).path)
    return (m.group(1) + "p") if m else ""


def variant_group_key(url):
    """同源多档归组键：同主机、去掉分辨率段与主清单文件名后的公共路径。"""
    p = urlparse(url)
    path = RES_IN_PATH_RE.sub("/", p.path)
    path = re.sub(r"/(?:video|playlist|index|master)\.m3u8$", "", path, flags=re.I)
    path = re.sub(r"/{2,}", "/", path).rstrip("/")
    return (p.netloc.lower(), path)


def parse_hls_levels(url, referer="", timeout=10):
    """请求 HLS 主清单，返回 [(height, 'WxH', abs_url), ...]；非主清单返回 []。"""
    try:
        man = _get_bytes(url, referer, timeout=timeout, retries=0).decode("utf-8", "replace")
    except Exception:
        return []
    if "#EXT-X-STREAM-INF" not in man:
        return []
    lines = [ln.strip() for ln in man.splitlines() if ln.strip()]
    levels = []
    for i, ln in enumerate(lines):
        if ln.startswith("#EXT-X-STREAM-INF"):
            rm = re.search(r"RESOLUTION=(\d+)x(\d+)", ln, re.I)
            for nxt in lines[i + 1:]:
                if nxt.startswith("#EXT-X-STREAM-INF"):
                    break
                if not nxt.startswith("#"):
                    h = int(rm.group(2)) if rm else 0
                    label = f"{rm.group(1)}x{rm.group(2)}" if rm else ""
                    levels.append((h, label, urljoin(url, nxt)))
                    break
    return levels


def select_video_variants(vids, referer="", log=None):
    """将同源多档视频归组并列出全部清晰度，供用户在下载选择页自选。

    返回 [(url, label, selected), ...]：
    - label 为清晰度标签（如 '1080p'），空字符串表示未识别；
    - 同一视频存在多个分辨率时全部列出，默认仅勾选最高档，避免误下多份。
    """
    groups = {}
    order = []
    for u in vids:
        key = variant_group_key(u)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(u)

    result = []
    for key in order:
        start = len(result)
        urls = groups[key]
        res_items = [(int(url_resolution(u)[:-1]), url_resolution(u), u)
                     for u in urls if url_resolution(u)]
        masters = [u for u in urls if MASTER_NAME_RE.search(urlparse(u).path)]

        if res_items:
            res_items.sort(key=lambda x: x[0], reverse=True)
            best_h = res_items[0][0]
            lv = parse_hls_levels(masters[0], referer) if masters else []
            top_h = max((x[0] for x in lv), default=0)
            # 主清单若实测有更高档，则把主清单放在首位并默认勾选（下载时自动选最高子流）
            if masters and top_h > best_h:
                result.append((masters[0], f"最高{top_h}p", True))
                for _, label, u in res_items:
                    result.append((u, label, False))
                if log:
                    log(f"  同源多档：主清单含更高档 {top_h}p，共 {1 + len(res_items)} 档可选")
                continue
            for i, (_, label, u) in enumerate(res_items):
                result.append((u, label, i == 0))
            # 主清单未超过已知最高档时也列出，供用户切换「自动最高」
            if masters:
                result.append((masters[0], f"最高{top_h}p" if top_h > 0 else "主清单", False))
            if (len(res_items) > 1 or masters) and log:
                labels = " / ".join(x[1] for x in res_items) + (" / 主清单" if masters else "")
                log(f"  同源多档：列出 {len(result) - start} 个选项（{labels}），默认勾选最高档")
        elif masters:
            lv = parse_hls_levels(masters[0], referer)
            if lv and len(lv) > 1:
                lv.sort(key=lambda x: x[0], reverse=True)
                for i, (h, _, u) in enumerate(lv):
                    label = f"{h}p" if h > 0 else ""
                    result.append((u, label, i == 0))
                if log:
                    labels = " / ".join(f"{x[0]}p" for x in lv if x[0] > 0)
                    log(f"  HLS 主清单展开 {len(lv)} 个分辨率（{labels}），默认勾选最高档")
            else:
                label = f"最高{max(x[0] for x in lv)}p" if lv and max(x[0] for x in lv) > 0 else ""
                result.append((masters[0], label, True))
        else:
            for u in urls:
                result.append((u, "", True))
    return result


def extract_page_meta(html_text):
    """提取网页标题（用于文件名）与 og:image（封面兜底）。"""
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.I | re.S)
    if m:
        title = htmlmod.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
    og = None
    m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', html_text, re.I)
    if not m:
        m = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', html_text, re.I)
    if m:
        og = htmlmod.unescape(m.group(1))
    return title, og


def _win_system_proxy():
    """读取 Windows 系统代理（HKCU Internet Settings），覆盖桌面双击运行场景。"""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as k:
            enabled, _ = winreg.QueryValueEx(k, "ProxyEnable")
            if not enabled:
                return ""
            srv, _ = winreg.QueryValueEx(k, "ProxyServer")
            srv = (srv or "").strip()
            if not srv:
                return ""
            if "=" in srv:
                parts = dict(p.split("=", 1) for p in srv.split(";") if "=" in p)
                srv = parts.get("https") or parts.get("http") or ""
            if srv and "://" not in srv:
                srv = "http://" + srv
            return srv
    except Exception:
        return ""


def detect_proxy(explicit=None):
    """探测可用代理：显式参数 > VG_HTTP_PROXY > 环境变量 > Windows 系统代理。
    Lightpanda 是独立进程，不读系统代理，必须显式 --http-proxy 传入。"""
    p = (explicit or "").strip()
    if p:
        return p if "://" in p else "http://" + p
    p = os.environ.get("VG_HTTP_PROXY", "").strip()
    if p:
        return p
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        v = os.environ.get(k, "").strip()
        if v and not v.startswith("no_proxy"):
            return v
    return _win_system_proxy()


# TLS 握手/域名级阻断特征：CONNECT 200 后对端直接 RST/EOF，常见于 SNI/Host 过滤
_TLS_BLOCK_RE = re.compile(
    r"(curl:\s*\(35\)|schannel:\s*failed to receive handshake|"
    r"Connection was reset|UNEXPECTED_EOF_WHILE_READING|"
    r"SSL connect error|ssl handshake failed|Empty reply from server|"
    r"curl:\s*\(52\)|curl:\s*\(56\)|SslConnectError)", re.I)


def is_tls_blocked(err_text):
    """判断错误信息是否为 TLS 握手/域名级阻断（非页面解析失败）。"""
    return bool(err_text and _TLS_BLOCK_RE.search(str(err_text)))


TLS_BLOCK_HINT = (
    "网络出口阻断：TLS 握手被对端断开（SNI/Host 级，代理与直连均失败）。"
    "请在界面「代理」框换用可访问的出口，或在浏览器打开后「另存为 HTML」粘贴到②源码框"
)


def _pow_challenge_info(html):
    """识别 JS SHA-256 工作量证明挑战页，返回 (cookie名, 挑战串, 前缀) 或 None。"""
    if not html or len(html) > 30000 or "sha256" not in html.lower():
        return None
    cm = re.search(r'var\s+c\s*=\s*["\']([0-9a-fA-F]+)["\']', html)
    pm = re.search(r'slice\(0,\s*(\d+)\)\s*===\s*["\'](0+)["\']', html)
    km = re.search(r'document\.cookie\s*=\s*["\']([A-Za-z0-9_]+)=', html)
    if not (cm and pm and km):
        return None
    prefix = pm.group(2)
    if len(prefix) > 6:
        return None
    return km.group(1), cm.group(1), prefix


def _pow_solve(html, max_seconds=15, limit=50000000):
    """本地穷举 SHA-256 求解 PoW 挑战，返回 (cookie名, 解) 或 None。"""
    info = _pow_challenge_info(html)
    if not info:
        return None
    name, challenge, prefix = info
    t0 = time.time()
    for n in range(limit):
        if hashlib.sha256(f"{challenge}:{n}".encode()).hexdigest().startswith(prefix):
            return name, str(n)
        if n and n % 500000 == 0 and time.time() - t0 > max_seconds:
            return None
    return None


def _parse_http_step(raw):
    """解析 curl -i 的单步响应（跳过 CONNECT 200 隧道行），返回 (状态码, 响应头文本, body字节)。"""
    try:
        ms = list(re.finditer(rb"(?m)^HTTP/1\.[01] (\d{3})[^\r\n]*\r?\n", raw))
        if not ms:
            return 0, "", raw
        last = ms[-1]
        status = int(last.group(1))
        end = raw.find(b"\r\n\r\n", last.end())
        sep = 4
        if end < 0:
            end = raw.find(b"\n\n", last.end())
            sep = 2
        if end < 0:
            return status, "", b""
        headers = raw[last.end():end].decode("utf-8", "replace")
        return status, headers, raw[end + sep:]
    except Exception:
        return 0, "", raw


def _header_get(headers, name):
    m = re.search(r"(?im)^" + re.escape(name) + r":\s*(.+?)\s*$", headers or "")
    return m.group(1).strip() if m else ""


def _curl_step(u, referer, timeout, cookie="", noproxy=False, proxy=""):
    """单步 HTTP 抓取（不自动跟随重定向），返回 (状态, 响应头, body, err)。
    不跟随重定向是必须的：curl -L 跨域名跳转会剥离手工 Cookie，导致 PoW 通关失效。
    """
    if not CURL:
        return 0, "", b"", "curl 不可用"
    cmd = [CURL, "-sSi", "--compressed", "--max-time", str(int(timeout))]
    if noproxy:
        cmd += ["--noproxy", "*"]
    elif proxy:
        cmd += ["--proxy", proxy]
    hdrs = browser_headers(u, referer, page_mode=True)
    if cookie:
        hdrs["Cookie"] = cookie
    for k, v in hdrs.items():
        cmd += ["-H", f"{k}: {v}"]
    cmd += ["--", u]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout + 8, creationflags=NO_WIN)
        status, headers, body = _parse_http_step(r.stdout or b"")
        return status, headers, body, r.stderr.decode("utf-8", "replace")
    except Exception as e:
        return 0, "", b"", str(e)


def _fetch_with_pow(url, timeout=90, proxy=""):
    """curl 单步抓取 + 本地 PoW 通关 + 手动跟随站群 301 重定向。
    返回 (html, 说明, 最终URL)；空 html 时说明包含失败原因。

    v1.3.4 实测修复（center.yyrlqucqp.cc / 海角站群）：
      1) 源域返回 301 到轮换域名（center/pqguz.eqfqbksog.cc）；
      2) 目标域返回 403 PoW 挑战页（hjv Cookie，SHA-256 前 3 位 000）；
      3) 旧实现把 Cookie 记在源域且用 curl -L 跨域跳转，Cookie 被剥离 → 反复 403；
      4) 现按「单步请求 → 手动跳转 → 当前域求解 PoW → 带 Cookie 重试当前域」闭环处理。
    """
    if not CURL:
        return "", "", ""
    cur = url
    cookie = ""
    pow_tries = {}
    pow_note = ""
    redirects = 0
    timeouts = 0
    steps = 0
    last_err = ""
    probe_timeout = min(10, timeout)
    while steps < 10:
        steps += 1
        status, hdrs, body, cerr = _curl_step(cur, "", probe_timeout,
                                              cookie=cookie, proxy=proxy)
        text = body.decode("utf-8", "replace")
        loc = _header_get(hdrs, "location")

        # 1) 手动跟随重定向；跨域时清空旧 Cookie，由新域下发自身 PoW 挑战
        if status in (301, 302, 303, 307, 308) and loc:
            nxt = urljoin(cur, loc)
            old_host = (urlparse(cur).netloc or "").lower().split(":")[0]
            new_host = (urlparse(nxt).netloc or "").lower().split(":")[0]
            if new_host != old_host:
                cookie = ""
                pow_tries.clear()
                pow_note = ""
            cur = nxt
            redirects += 1
            continue

        # 2) PoW 挑战：本地秒解并带 Cookie 立即重试当前 URL
        info = _pow_challenge_info(text)
        if info:
            ckey = ((urlparse(cur).netloc or "").lower().split(":")[0], info[1])
            if pow_tries.get(ckey, 0) >= 2:
                return "", "站点要求JS PoW验证，自动求解后仍被拦截", cur
            pow_tries[ckey] = pow_tries.get(ckey, 0) + 1
            solved = _pow_solve(text)
            if not solved:
                return "", "站点要求JS PoW验证，自动求解失败", cur
            name, val = solved
            host = (urlparse(cur).netloc or "").lower().split(":")[0]
            cookie = f"{name}={val}"
            pow_note = f"PoW自动通关({name}={val})"
            POW_COOKIES[host] = cookie
            continue

        # 3) 成功拿到页面
        if status == 200 and text.strip():
            notes = [pow_note] if pow_note else []
            if redirects:
                notes.append(f"重定向{redirects}次→{urlparse(cur).netloc}")
            return text, " ".join(notes) or "curl快速抓取", cur

        # 4) CloudFront 偶发 0 字节挂起（curl 28）：换连接重试一次，仍超时则直连对照并给出诊断
        if "curl: (28)" in cerr or "timed out" in cerr.lower():
            timeouts += 1
            if timeouts <= 1:
                last_err = "连接超时，重试中"
                continue
            dstatus, _, dbody, derr = _curl_step(cur, "", min(6, probe_timeout),
                                                 cookie=cookie, noproxy=True)
            if dbody.strip() and not is_tls_blocked(derr):
                return dbody.decode("utf-8", "replace"), "直连抓取成功", cur
            return "", "网络出口无响应（代理与直连均超时）：请更换可用代理，或用浏览器另存 HTML 粘贴到②源码框", cur

        # 5) TLS 握手/域名级阻断
        if is_tls_blocked(cerr) and not text.strip():
            dstatus, _, dbody, derr = _curl_step(cur, "", min(8, probe_timeout),
                                                 cookie=cookie, noproxy=True)
            if dbody.strip() and not is_tls_blocked(derr):
                return dbody.decode("utf-8", "replace"), "直连抓取成功", cur
            return "", TLS_BLOCK_HINT, cur

        last_err = f"HTTP {status}" if status else (cerr.strip()[:160] or last_err)
        break
    return "", last_err or "页面抓取失败", cur


def fetch_html(lp_path, url, timeout=90):
    """抓取页面 HTML。

    v1.3.4 实测修正：站群（center.yyrlqucqp.cc）采用「301 域名轮换 + PoW 挑战」，
    优先走单步 curl + 本地 PoW 闭环（毫秒级完成），Lightpanda 仅作纯 JS 渲染兜底。
    """
    if not re.match(r"^https?://", url, re.I):
        return "", "仅支持 http(s) 页面地址"
    probe_timeout = min(15, timeout)
    proxy = detect_proxy()

    # 1) curl 单步 + PoW 通关 + 手动跟随重定向（毫秒级，绝不卡死）
    fast_html, fast_err, final_url = _fetch_with_pow(url, timeout, proxy)
    if fast_html.strip():
        LAST_FETCH_INFO[url] = {"final_url": final_url, "note": fast_err}
        return fast_html, fast_err
    if ("出口无响应" in fast_err or fast_err == TLS_BLOCK_HINT
            or "自动求解" in fast_err or is_tls_blocked(fast_err)):
        return "", fast_err

    # 2) Lightpanda JS 渲染兜底（超时收紧，避免长时间无响应）
    lp_timeout = min(30, timeout)
    cmd = [lp_path, "fetch", url, "--dump", "html",
           "--insecure-disable-tls-host-verification"]
    proxy = detect_proxy()
    if proxy:
        cmd += ["--http-proxy", proxy]
    html, err = "", ""
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=lp_timeout, creationflags=NO_WIN,
        )
        html = proc.stdout.decode("utf-8", "replace")
        raw_err = proc.stderr.decode("utf-8", "replace")
        # Lightpanda 常输出大量 Vue warn，避免刷屏状态栏，只保留简短摘要
        if not html.strip() and raw_err.strip():
            err = f"Lightpanda 无输出（{len(raw_err)} 字符日志）"
        elif raw_err.strip() and "warn" not in raw_err.lower():
            err = raw_err[:200]
    except subprocess.TimeoutExpired:
        err = f"Lightpanda 超时({lp_timeout}s)"
    except Exception as e:
        err = str(e)

    # 3) curl 兜底（browser_headers 自动携带已保存的 PoW Cookie）
    if not html.strip() and CURL:
        try:
            html = _curl_bytes(url, "", min(20, timeout)).decode("utf-8", "replace")
            if html.strip():
                err = (err + " | curl兜底成功").strip(" |")
        except Exception as e:
            err = (err + f" | curl兜底失败: {e}").strip(" |")

    # 4) 兜底若拿到 PoW 挑战页，补做求解
    if _pow_challenge_info(html):
        solved = _pow_solve(html)
        host = (urlparse(url).netloc or "").lower().split(":")[0]
        if solved:
            name, val = solved
            POW_COOKIES[host] = f"{name}={val}"
            try:
                html = _curl_bytes(url, "", min(20, timeout)).decode("utf-8", "replace")
                err = (err + f" | PoW自动通关({name}={val})").strip(" |")
            except Exception as e:
                POW_COOKIES.pop(host, None)
                err = (err + f" | PoW重取失败: {e}").strip(" |")
        else:
            err = (err + " | 站点要求JS PoW验证，自动求解失败").strip(" |")
    return html, err


def is_local_source(value):
    """输入框里的一行可以是本地 HTML 源码文件（含 file:// URI）。"""
    if not value:
        return False
    if value.lower().startswith("file://"):
        return True
    return os.path.isfile(value)


def load_local_html(value):
    if value.lower().startswith("file://"):
        value = urlparse(value).path
        if value.startswith("/") and len(value) > 2 and value[2] == ":":
            value = value[1:]
    try:
        with open(value, "rb") as f:
            raw = f.read()
    except Exception:
        return ""
    for enc in ("utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def page_source_url(html, fallback=""):
    """从 canonical / og:url 还原页面原始 URL，用作相对地址基准和下载 Referer。"""
    patterns = (
        r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)',
        r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']([^"\']+)',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:url["\']',
    )
    for pat in patterns:
        m = re.search(pat, html or "", re.I)
        if m:
            u = htmlmod.unescape(m.group(1)).strip()
            if re.match(r"^https?://", u, re.I):
                return u
    return fallback


def refresh_video_url(source_page, old_url, lp_path=None):
    html = ""
    if lp_path and os.path.isfile(lp_path):
        html, _ = fetch_html(lp_path, source_page, timeout=120)
    if not html:
        try:
            req = urllib.request.Request(source_page, headers=browser_headers(source_page))
            html = urllib.request.urlopen(req, timeout=60, context=SSL_CTX).read().decode("utf-8", "replace")
        except Exception:
            return None
    fresh = extract_videos(html, source_page)
    def pathkey(u):
        p = urlparse(u)
        return (p.netloc, p.path)
    old_key = pathkey(old_url)
    for u in fresh:
        if pathkey(u) == old_key:
            return u
    if old_url.lower().split("?")[0].endswith(".m3u8"):
        for u in fresh:
            if u.lower().split("?")[0].endswith(".m3u8") and "h265" not in u.lower():
                return u
    return fresh[0] if fresh else None


# ---------------- 下载核心 ----------------

def find_curl():
    """Windows 10+ 自带 curl.exe；作为 urllib 被 CDN 指纹拦截时的备用下载后端。"""
    for c in (os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                           "System32", "curl.exe"), "curl"):
        try:
            if shutil.which(c) or os.path.isfile(c):
                return c
        except Exception:
            pass
    return None


CURL = find_curl()


def _curl_bytes(u, referer, timeout):
    if not CURL:
        raise RuntimeError("curl 不可用")
    cmd = [CURL, "-fsSL", "--max-time", str(int(timeout))]
    for k, v in browser_headers(u, referer).items():
        cmd += ["-H", f"{k}: {v}"]
    cmd.append(u)
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=timeout + 10, creationflags=NO_WIN)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError(r.stderr.decode("utf-8", "replace")[:200] or "curl 下载失败")
    return r.stdout


def _curl_probe_ex(u, referer, timeout, noproxy=False):
    """允许 4xx 的裸抓取，返回 (stdout, stderr, returncode)。"""
    if not CURL:
        return b"", "curl 不可用", -1
    cmd = [CURL, "-sSL", "--max-time", str(int(timeout))]
    if noproxy:
        cmd += ["--noproxy", "*"]
    for k, v in browser_headers(u, referer).items():
        cmd += ["-H", f"{k}: {v}"]
    cmd.append(u)
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout + 10, creationflags=NO_WIN)
        return r.stdout or b"", r.stderr.decode("utf-8", "replace"), r.returncode
    except Exception as e:
        return b"", str(e), -1


def _curl_probe(u, referer, timeout):
    """允许 4xx 的裸抓取，用于读取 PoW 挑战页/错误页响应体。"""
    body, _, _ = _curl_probe_ex(u, referer, timeout)
    return body


def _get_bytes(u, referer, timeout=60, retries=2):
    last = None
    for _ in range(retries + 1):
        try:
            req = urllib.request.Request(u, headers=browser_headers(u, referer))
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
                return r.read()
        except Exception as e:
            last = e
            if CURL:
                try:
                    return _curl_bytes(u, referer, timeout)
                except Exception as e2:
                    last = e2
    raise last


def _parse_key(manifest, m3u8_url, referer):
    km = re.search(r"#EXT-X-KEY:([^\n]+)", manifest)
    if not km:
        return None, None, "NONE"
    line = km.group(1)
    mm = re.search(r"METHOD=([\w-]+)", line)
    method = mm.group(1) if mm else "NONE"
    if method == "NONE":
        return None, None, "NONE"
    if method != "AES-128":
        raise RuntimeError("不支持的加密方式: " + method)
    uri_m = re.search(r'URI="([^"]+)"', line)
    if not uri_m:
        raise RuntimeError("EXT-X-KEY 缺少 URI")
    key = _get_bytes(urljoin(m3u8_url, uri_m.group(1)), referer)
    if len(key) not in (16, 24, 32):
        raise RuntimeError(f"密钥长度异常: {len(key)} bytes")
    iv = None
    iv_m = re.search(r"IV=0x([0-9a-fA-F]+)", line)
    if iv_m:
        try:
            iv = bytes.fromhex(iv_m.group(1))
        except ValueError:
            iv = None
    return key, iv, method


def _check_manifest(man, url=""):
    """校验清单有效性，避免把 403 挑战页或空响应当成 m3u8 下载。"""
    if not man or not man.strip():
        raise RuntimeError("m3u8 返回空内容（签名可能已失效或触发限流），请重新扫描获取新链接")
    head = man.lstrip()[:600].lower()
    if not head.startswith("#extm3u"):
        if any(k in head for k in ("attention required", "just a moment",
                                   "cf-browser-verification", "challenge-platform",
                                   "cloudflare")):
            raise RuntimeError("CDN 返回 Cloudflare 挑战页，需浏览器通过验证后重试（或导出源码/带 Cookie 请求）")
        if "<!doctype" in head or "<html" in head:
            raise RuntimeError("返回的不是 m3u8 清单，而是网页（403/登录/验证页），请重新获取带签名的链接")
        raise RuntimeError("返回的不是有效 m3u8 清单")


def _manifest(url, referer):
    """拉取 m3u8 文本，处理 master/nested playlist，自动选择最高清晰度档位。
    返回 (manifest文本, 有效url)。
    """
    for _ in range(3):
        man = _get_bytes(url, referer).decode("utf-8", "replace")
        _check_manifest(man, url)
        lines = [ln.strip() for ln in man.splitlines() if ln.strip()]
        nc = [ln for ln in lines if not ln.startswith("#")]
        if "#EXT-X-STREAM-INF" in man:
            levels = []
            for i, ln in enumerate(lines):
                if ln.startswith("#EXT-X-STREAM-INF"):
                    rm = re.search(r"RESOLUTION=(\d+)x(\d+)", ln, re.I)
                    bm = re.search(r"BANDWIDTH=(\d+)", ln, re.I)
                    for nxt in lines[i + 1:]:
                        if nxt.startswith("#EXT-X-STREAM-INF"):
                            break
                        if not nxt.startswith("#"):
                            levels.append((int(rm.group(2)) if rm else 0,
                                           int(bm.group(1)) if bm else 0,
                                           urljoin(url, nxt)))
                            break
            if levels:
                levels.sort(key=lambda x: (x[0], x[1]), reverse=True)
                url = levels[0][2]
                continue
        if nc and all(ln.lower().split("?")[0].endswith(".m3u8") for ln in nc):
            url = urljoin(url, nc[0])
            continue
        return man, url
    raise RuntimeError("m3u8 主清单嵌套层级过深")


def _decrypt(data, method, key, iv, media_seq, idx):
    if method != "AES-128":
        return data
    civ = iv if iv is not None else (media_seq + idx).to_bytes(16, "big")
    data = AES.new(key, AES.MODE_CBC, civ).decrypt(data)
    if data:
        pad = data[-1]
        if 1 <= pad <= 16 and data[-pad:] == bytes([pad]) * pad:
            data = data[:-pad]
    return data


def download_m3u8(url, dest, referer, msg_q, stop_evt):
    """下载合并 m3u8，支持 AES-128 解密与 fMP4。返回中间文件路径。"""
    manifest, url = _manifest(url, referer)
    key, iv, method = _parse_key(manifest, url, referer)
    if method == "AES-128" and not HAS_AES:
        raise RuntimeError("该视频为 AES-128 加密，但未安装 pycryptodome")

    segs = [ln.strip() for ln in manifest.splitlines()
            if ln.strip() and not ln.startswith("#")]
    if not segs:
        raise RuntimeError("m3u8 中没有可下载分片")

    map_m = re.search(r"#EXT-X-MAP:([^\n]+)", manifest)
    is_fmp4 = bool(map_m) and any(".m4s" in s.lower() for s in segs[:3])
    out = (dest if dest.lower().endswith(".mp4") else os.path.splitext(dest)[0] + ".mp4") \
        if is_fmp4 else (dest if dest.lower().endswith(".ts") else os.path.splitext(dest)[0] + ".ts")

    seq_m = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", manifest)
    media_seq = int(seq_m.group(1)) if seq_m else 0
    total = len(segs)
    ctrl = stop_evt if isinstance(stop_evt, TaskControl) else None
    seg_offset = min(ctrl.seg_offset, total) if ctrl else 0
    msg_q.put(("progress", seg_offset, total))

    with open(out, "ab" if seg_offset > 0 else "wb") as f:
        if seg_offset == 0 and is_fmp4:
            uri_m = re.search(r'URI="([^"]+)"', map_m.group(1))
            if uri_m:
                init = _get_bytes(urljoin(url, uri_m.group(1)), referer)
                if "METHOD=AES-128" in map_m.group(1):
                    init = _decrypt(init, method, key, iv, media_seq, 0)
                f.write(init)
        for i in range(seg_offset, total):
            _pause_and_stop(stop_evt)
            data = _get_bytes(urljoin(url, segs[i]), referer)
            f.write(_decrypt(data, method, key, iv, media_seq, i))
            f.flush()
            if ctrl is not None:
                ctrl.seg_offset = i + 1
            msg_q.put(("progress", i + 1, total))
    return out


def download_direct(url, dest, referer, msg_q, stop_evt):
    """直链下载；TaskControl 时支持暂停等待与 HTTP Range 断点续传。"""
    ctrl = stop_evt if isinstance(stop_evt, TaskControl) else None
    done = ctrl.byte_offset if ctrl else 0
    headers = browser_headers(url, referer)
    if done > 0:
        headers["Range"] = f"bytes={done}-"
    try:
        resp = urllib.request.urlopen(
            urllib.request.Request(url, headers=headers), timeout=60, context=SSL_CTX)
    except urllib.error.HTTPError as e:
        if done > 0 and e.code in (400, 416, 501):
            # 服务器不支持 Range：从头重下
            done = 0
            if ctrl is not None:
                ctrl.byte_offset = 0
            resp = urllib.request.urlopen(
                urllib.request.Request(url, headers=browser_headers(url, referer)),
                timeout=60, context=SSL_CTX)
        else:
            raise
    with resp, open(dest, "ab" if done > 0 else "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0) + done
        while True:
            _pause_and_stop(stop_evt)
            chunk = resp.read(262144)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if ctrl is not None:
                ctrl.byte_offset = done
            if total:
                msg_q.put(("progress", done, total))


def convert_to_mp4(src, final, ff):
    """把中间文件统一封装为 MP4（尽量无损 stream copy）。"""
    if not ff:
        if src.lower().endswith(".mp4"):
            if os.path.abspath(src) != os.path.abspath(final):
                shutil.move(src, final)
            return final
        raise RuntimeError("未找到 ffmpeg，无法转换为 MP4")
    if os.path.abspath(src) == os.path.abspath(final):
        return final
    # 先尝试无损封装（TS/H264/AAC 适用）
    r = subprocess.run(
        [ff, "-y", "-i", src, "-c", "copy", "-bsf:a", "aac_adtstoasc",
         "-movflags", "+faststart", final],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900,
        creationflags=NO_WIN,
    )
    ok = r.returncode == 0 and os.path.exists(final) and os.path.getsize(final) > 0
    if not ok:
        # 编码不兼容时重编码
        if os.path.exists(final):
            os.remove(final)
        r = subprocess.run(
            [ff, "-y", "-i", src, "-c:v", "libx264", "-preset", "veryfast",
             "-c:a", "aac", "-movflags", "+faststart", final],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800,
            creationflags=NO_WIN,
        )
        if r.returncode != 0 or not os.path.exists(final) or os.path.getsize(final) == 0:
            raise RuntimeError("ffmpeg 转换为 MP4 失败")
    if os.path.abspath(src) != os.path.abspath(final):
        try:
            os.remove(src)
        except OSError:
            pass
    return final


# ---------------- 封面 / 时长探测 ----------------

def fmt_duration(sec):
    sec = int(sec or 0)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def make_thumb(frame_path, duration, out_path):
    """缩放封面并在右下角叠加时长，返回输出路径。"""
    im = Image.open(frame_path).convert("RGB")
    im.thumbnail(THUMB_MAX)
    draw = ImageDraw.Draw(im)
    text = fmt_duration(duration) if duration else "--:--"
    fs = max(20, int(im.width / 13))   # 字号随封面尺寸放大
    try:
        font = ImageFont.truetype("arial.ttf", fs)
    except Exception:
        try:
            font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", fs)
        except Exception:
            font = ImageFont.load_default()
    try:
        bb = draw.textbbox((0, 0), text, font=font)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
    except Exception:
        tw, th = len(text) * 11, 20
    x, y = im.width - tw - 14, im.height - th - 12
    draw.rounded_rectangle([x - 7, y - 5, im.width - 3, im.height - 2], radius=5, fill=(0, 0, 0))
    draw.text((x, y), text, fill=(255, 255, 255), font=font)
    im.save(out_path, "JPEG", quality=85)
    return out_path


def probe_video(url, source, og_image, tag, msg_q=None):
    """探测单个视频的时长与封面。返回 (duration秒, 缩略图路径)。"""
    dur = 0
    thumb = None
    ff = find_ffmpeg()
    td = thumbs_dir()
    raw_f = frame_f = None
    try:
        is_m3u8 = url.lower().split("?")[0].endswith(".m3u8")
        if is_m3u8:
            man, u2 = _manifest(url, source)
            durs = [float(x) for x in re.findall(r"#EXTINF:([\d.]+)", man)]
            dur = int(sum(durs))
            key, iv, method = _parse_key(man, u2, source)
            segs = [ln.strip() for ln in man.splitlines()
                    if ln.strip() and not ln.startswith("#")]
            if segs and ff and (method == "NONE" or HAS_AES):
                data = _get_bytes(urljoin(u2, segs[0]), source, timeout=40)
                map_m = re.search(r"#EXT-X-MAP:([^\n]+)", man)
                is_fmp4 = bool(map_m) and any(".m4s" in s.lower() for s in segs[:3])
                if is_fmp4:
                    uri_m = re.search(r'URI="([^"]+)"', map_m.group(1))
                    init = _get_bytes(urljoin(u2, uri_m.group(1)), source, timeout=40)
                    data = init + data
                elif method == "AES-128":
                    seq_m = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", man)
                    seq = int(seq_m.group(1)) if seq_m else 0
                    data = _decrypt(data, method, key, iv, seq, 0)
                raw_f = os.path.join(td, f"_raw_{tag}.media")
                with open(raw_f, "wb") as f:
                    f.write(data)
                frame_f = os.path.join(td, f"_frame_{tag}.jpg")
                subprocess.run(
                    [ff, "-y", "-i", raw_f, "-frames:v", "1", "-q:v", "4", frame_f],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
                    creationflags=NO_WIN,
                )
        else:
            # 直链：ffmpeg 直接从网络截帧并读时长
            if ff:
                frame_f = os.path.join(td, f"_frame_{tag}.jpg")
                subprocess.run(
                    [ff, "-y", "-ss", "1", "-i", url, "-frames:v", "1", "-q:v", "4", frame_f],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
                    creationflags=NO_WIN,
                )
                if not dur:
                    r = subprocess.run(
                        [ff, "-i", url], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45,
                        creationflags=NO_WIN,
                    )
                    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr.decode("utf-8", "replace"))
                    if m:
                        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(float(m.group(3)))

        # 封面兜底：截帧失败时用 og:image
        if (not frame_f or not os.path.isfile(frame_f)) and og_image:
            try:
                data = _get_bytes(urljoin(source, og_image), source, timeout=30)
                frame_f = os.path.join(td, f"_frame_{tag}.img")
                with open(frame_f, "wb") as f:
                    f.write(data)
            except Exception:
                frame_f = None

        if frame_f and os.path.isfile(frame_f):
            thumb = os.path.join(td, f"thumb_{tag}.jpg")
            make_thumb(frame_f, dur, thumb)
    except Exception:
        thumb = None
    finally:
        for p in (raw_f,):
            if p:
                try:
                    os.remove(p)
                except OSError:
                    pass
    return dur, thumb


def safe_filename_from_title(title, url, index):
    """用网页标题生成合法文件名（MP4），空标题时退回 URL 文件名。"""
    base = title.strip() if title else ""
    base = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", base)
    base = re.sub(r"\s+", " ", base).strip(" ._")
    if not base:
        base = os.path.splitext(os.path.basename(urlparse(url).path))[0] or "video"
    base = base[:80]
    return f"{base}_{index}.mp4"


# ---------------- GUI ----------------

class TaggedQueue:
    """给进度消息打上任务编号，便于并发下载时聚合显示总进度。"""
    def __init__(self, q, tag):
        self.q = q
        self.tag = tag

    def put(self, msg):
        if msg and msg[0] == "progress":
            self.q.put(("progress", msg[1], msg[2], self.tag))
        else:
            self.q.put(msg)


class TaskControl:
    """单个下载任务的暂停 / 继续 / 停止控制，并记录断点偏移以支持续传。"""
    def __init__(self, global_stop=None):
        self.pause_evt = threading.Event()   # set = 暂停中
        self.stop_evt = threading.Event()    # set = 已停止
        self.wake_evt = threading.Event()    # 用于立即唤醒暂停等待
        self.global_stop = global_stop
        self.seg_offset = 0     # m3u8 已写分片数
        self.byte_offset = 0    # 直链已写字节数
        self.thread = None      # 该任务的下载线程（供重新下载判断）

    def pause(self):
        self.pause_evt.set()

    def resume(self):
        self.pause_evt.clear()
        self.wake_evt.set()

    def stop(self):
        self.stop_evt.set()
        self.pause_evt.clear()
        self.wake_evt.set()

    def is_paused(self):
        return self.pause_evt.is_set()

    def is_stopped(self):
        return self.stop_evt.is_set() or (self.global_stop is not None and self.global_stop.is_set())

    def check_stop(self):
        if self.is_stopped():
            raise RuntimeError("已停止")

    def wait_if_paused(self):
        self.check_stop()
        while self.pause_evt.is_set():
            self.check_stop()
            self.wake_evt.wait(0.2)
            self.wake_evt.clear()
        self.check_stop()


def _pause_and_stop(stop_evt):
    """下载循环每步检查：兼容旧 threading.Event 与新 TaskControl。"""
    if isinstance(stop_evt, TaskControl):
        stop_evt.wait_if_paused()
        stop_evt.check_stop()
    elif stop_evt.is_set():
        raise RuntimeError("已取消")


class App:
    def __init__(self, root):
        self.root = root
        root.title(APP_TITLE)
        # 高度按屏幕自适应：确保底部"选择下载文件夹"区域始终可见，
        # 不被中间视频列表/封面预览挤出窗口（旧版固定 760 会挤掉第③区）。
        try:
            _sh = root.winfo_screenheight()
            _win_h = max(780, min(_sh - 70, 1000))
        except Exception:
            _win_h = 860
        root.geometry(f"1180x{_win_h}")
        self.msg_q = queue.Queue()
        self.scan_stop = threading.Event()
        self.dl_stop = threading.Event()
        self._prog_by_task = {}   # 并发下载时各任务的分片进度 {tag: (done, total)}
        self.items = []           # dict: url, source, title, selected, duration, thumb, tag
        self.lp_path = find_lightpanda()
        self.ff_path = find_ffmpeg()
        # 优先恢复上次选择的下载目录，否则默认程序目录下的 downloads
        self.outdir = tk.StringVar(value=load_download_dir() or os.path.join(app_dir(), "downloads"))
        self._cur_thumb = None    # 防止 PhotoImage 被 GC
        self.clip_watch = True    # 剪贴板自动识别开关（默认开启）
        self._last_clip = ""      # 上一次读到的剪贴板内容
        self.url_results = {}     # 网址 -> 最近一次扫描是否识别到视频（False 即标红）
        self._base_proxy = detect_proxy()  # 启动时的默认代理，用于「清除代理」恢复
        self.scanning = False     # 扫描/重新识别进行中，避免重复点击
        saved_proxy = load_proxy_setting()
        if saved_proxy:
            for k in ("VG_HTTP_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
                os.environ[k] = saved_proxy
        self._build_ui()
        # 剪贴板默认开启：先记录当前内容，避免把开机前复制的旧网址误加进来
        self._last_clip = self._clipboard_text()
        self.root.after(100, self._drain_queue)
        self.root.after(800, self._poll_clipboard)

    def _build_ui(self):
        # ===== 底部状态区：先 pack 贴底，保证状态/进度条始终可见 =====
        pb = ttk.Frame(self.root, padding=(8, 0, 8, 8))
        pb.pack(side="bottom", fill="x")
        self.prog = ttk.Progressbar(pb, mode="determinate")
        self.prog.pack(fill="x")

        self.status = tk.StringVar(value="就绪")
        ttk.Label(self.root, textvariable=self.status, anchor="w",
                  padding=(10, 4)).pack(side="bottom", fill="x")

        # ===== 顶部功能区：下载位置 + 功能按钮 + 总在最前 + 剪贴板监听 =====
        # 浏览器(lightpanda)与 ffmpeg 路径改为自动查找，界面不再显示选择框。
        # 仍保留 lp_var/ff_var 两个 StringVar（填自动查到的路径），
        # 供 start_scan / start_download 直接使用，避免改动核心逻辑。
        self.lp_var = tk.StringVar(value=self.lp_path or "")
        self.ff_var = tk.StringVar(value=self.ff_path or "")

        top = ttk.Frame(self.root, padding=(8, 6, 8, 4))
        top.pack(side="top", fill="x")

        # 第一行：下载位置、并发数、下载/取消按钮
        row1 = ttk.Frame(top)
        row1.pack(fill="x")
        ttk.Label(row1, text="下载到:", font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        ttk.Entry(row1, textvariable=self.outdir, width=46).pack(side="left", padx=4)
        ttk.Button(row1, text="选择文件夹", command=self.pick_dir).pack(side="left", padx=2)
        ttk.Label(row1, text="同时下载:", padding=(12, 0, 2, 0)).pack(side="left")
        try:
            workers = max(1, min(50, int(os.environ.get("VG_CONCURRENT", "3"))))
        except ValueError:
            workers = 3
        self.concurrent_var = tk.IntVar(value=workers)
        ttk.Spinbox(row1, from_=1, to=50, width=4, textvariable=self.concurrent_var).pack(side="left")
        ttk.Label(row1, text="个视频").pack(side="left", padx=(2, 0))
        self.dl_btn = ttk.Button(row1, text="下载选中项", command=self.start_download)
        self.dl_btn.pack(side="left", padx=(14, 4))
        self.cancel_btn = ttk.Button(row1, text="取消下载", command=self.cancel_download, state="disabled")
        self.cancel_btn.pack(side="left", padx=4)

        # 第二行：总在最前 + 剪贴板监听开关 + 自定义代理（换出口绕过域名阻断）
        row2 = ttk.Frame(top)
        row2.pack(fill="x", pady=(6, 0))
        self.topmost = False
        self.top_btn = ttk.Button(row2, text="总在最前：关", command=self.toggle_topmost)
        self.top_btn.pack(side="left")
        self.clip_btn = ttk.Button(row2, text="剪贴板监听：开", command=self.toggle_clipboard)
        self.clip_btn.pack(side="left", padx=6)
        ttk.Label(row2, text="代理:", padding=(12, 0, 2, 0)).pack(side="left")
        self.proxy_var = tk.StringVar(value=load_proxy_setting() or self._base_proxy)
        proxy_entry = ttk.Entry(row2, textvariable=self.proxy_var, width=26)
        proxy_entry.pack(side="left", padx=2)
        proxy_entry.bind("<Return>", lambda e: self.apply_proxy())
        ttk.Button(row2, text="应用代理", command=self.apply_proxy).pack(side="left", padx=2)
        ttk.Label(row2, text="留空=自动；域名被阻断时可换可用出口",
                  foreground="#555").pack(side="left", padx=10)

        f1 = ttk.LabelFrame(self.root, text="① 输入网址（每行一个）", padding=8)
        f1.pack(side="top", fill="x", padx=8, pady=4)
        self.url_text = tk.Text(f1, height=5, wrap="none")
        self.url_text.tag_configure("fail", foreground="#d00")  # 未识别到视频的网址标红
        self.url_text.pack(fill="x")
        self.url_text.bind("<KeyRelease>", lambda e: self._update_rescan_state())
        btn1 = ttk.Frame(f1)
        btn1.pack(fill="x", pady=4)
        self.scan_btn = ttk.Button(btn1, text="扫描识别（网址+源码）", command=self.start_scan)
        self.scan_btn.pack(side="left")
        self.rescan_btn = ttk.Button(btn1, text="重新识别失败网址",
                                     command=self.rescan_failed, state="disabled")
        self.rescan_btn.pack(side="left", padx=6)
        self.fail_var = tk.StringVar(value="")
        ttk.Label(btn1, textvariable=self.fail_var, foreground="#d00").pack(side="left", padx=(2, 6))
        ttk.Button(btn1, text="清空网址", command=self.clear_urls).pack(side="left", padx=6)
        ttk.Label(btn1, text="扫描识别封面与时长，下载统一 MP4",
                  foreground="#555").pack(side="left", padx=10)

        # ② 粘贴网页源码：站点被网络封锁时，把浏览器另存的 HTML 整段粘进来，
        # 直接走同一套解码/识别流程；来源地址从 canonical/og:url 还原。
        f_src = ttk.LabelFrame(self.root, text="② 粘贴网页源码（可选，优先解析）", padding=8)
        f_src.pack(side="top", fill="x", padx=8, pady=4)
        src_wrap = ttk.Frame(f_src)
        src_wrap.pack(fill="x")
        self.src_text = tk.Text(src_wrap, height=4, wrap="none")
        self.src_text.pack(side="left", fill="x", expand=True)
        src_sb = ttk.Scrollbar(src_wrap, orient="vertical", command=self.src_text.yview)
        self.src_text.configure(yscrollcommand=src_sb.set)
        src_sb.pack(side="right", fill="y")
        btn_src = ttk.Frame(f_src)
        btn_src.pack(fill="x", pady=4)
        ttk.Button(btn_src, text="清空源码",
                   command=lambda: self.src_text.delete("1.0", "end")).pack(side="left")
        ttk.Label(btn_src, text="网页另存为 HTML 后整段粘贴；自动还原来源地址用于下载",
                  foreground="#555").pack(side="left", padx=10)

        f2 = ttk.LabelFrame(self.root, text="③ 选择视频并预览封面", padding=8)
        f2.pack(fill="both", expand=True, padx=8, pady=4)
        paned = ttk.Panedwindow(f2, orient="horizontal")
        paned.pack(fill="both", expand=True)

        left = ttk.Frame(paned)
        # 列：删掉"视频地址"列，末尾新增"下载状态"列。
        # 失败状态显示为红色"失败·点击重试"样式，点击该单元格即可重新解析并下载。
        cols = ("sel", "idx", "title", "dur", "res", "source", "status")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="browse")
        for c, txt, w, anc in (("sel", "✓", 34, "center"), ("idx", "#", 38, "center"),
                               ("title", "网页标题", 230, "w"), ("dur", "时长", 66, "center"),
                               ("res", "分辨率", 72, "center"),
                               ("source", "来源网页", 280, "w"), ("status", "下载状态", 104, "center")):
            self.tree.heading(c, text=txt)
            self.tree.column(c, width=w, anchor=anc)
        # 状态列 tag 着色：成功绿、失败红、下载中蓝；失败项加下划线模拟按钮
        self.tree.tag_configure("ok", foreground="#0a7")
        self.tree.tag_configure("fail", foreground="#d00", font=("Microsoft YaHei UI", 9, "underline"))
        self.tree.tag_configure("running", foreground="#06c")
        self.tree.tag_configure("paused", foreground="#e80")
        self.tree.tag_configure("stopped", foreground="#888")
        sb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Button-1>", self.toggle_sel)
        self.tree.bind("<Motion>", self._on_tree_motion)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Button-3>", self.show_context_menu)
        self._build_context_menu()
        bf = ttk.Frame(left)
        bf.pack(fill="x", pady=4)
        ttk.Button(bf, text="全选", command=lambda: self.select_all(True)).pack(side="left")
        ttk.Button(bf, text="全不选", command=lambda: self.select_all(False)).pack(side="left", padx=6)
        self.count_var = tk.StringVar(value="共 0 个视频，已选 0")
        ttk.Label(bf, textvariable=self.count_var).pack(side="left", padx=10)
        paned.add(left, weight=3)

        right = ttk.Frame(paned, padding=6)
        # 顶部留白让封面整体下移；用固定像素高度的容器承载封面，
        # 避免旧写法 height=22（22 行文本 ≈ 350px）把整个面板撑高、
        # 进而把底部下载区挤出窗口。COVER_FIT=(400,460)，容器给到 470px。
        ttk.Frame(right, height=70).pack(fill="x")
        cover_box = tk.Frame(right, width=416, height=470, bg="#1c1c1c")
        cover_box.pack(padx=6, pady=(6, 8))
        cover_box.pack_propagate(False)   # 固定高度，不随 label 内容变化
        self.cover_lbl = tk.Label(cover_box, text="（点击左侧视频查看封面）", bg="#1c1c1c", fg="#bbb",
                                  justify="center")
        self.cover_lbl.pack(fill="both", expand=True)
        self.cover_title = tk.StringVar(value="")
        self.cover_meta = tk.StringVar(value="")
        ttk.Label(right, textvariable=self.cover_title, wraplength=380,
                  font=("Microsoft YaHei UI", 11, "bold")).pack(fill="x", padx=6, pady=(4, 0))
        ttk.Label(right, textvariable=self.cover_meta, foreground="#0a7", wraplength=380,
                  font=("Microsoft YaHei UI", 10)).pack(fill="x", padx=6, pady=(2, 0))
        paned.add(right, weight=2)

    # ---------- UI helpers ----------
    def toggle_topmost(self):
        self.topmost = not self.topmost
        self.root.attributes("-topmost", self.topmost)
        self.top_btn.configure(text="总在最前：开" if self.topmost else "总在最前：关")

    def apply_proxy(self):
        """应用自定义代理：同时影响 curl 子进程与 Lightpanda，并持久化到 settings.json。"""
        val = self.proxy_var.get().strip()
        if val and "://" not in val:
            val = "http://" + val
        if val and not re.match(r"^https?://[^/\s:]+(:\d+)?/?$", val, re.I):
            messagebox.showwarning("代理格式错误",
                                   "请输入如 http://127.0.0.1:7890 的代理地址，或留空使用自动探测")
            return
        effective = val or self._base_proxy
        for k in ("VG_HTTP_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            if effective:
                os.environ[k] = effective
            else:
                os.environ.pop(k, None)
        save_proxy_setting(val)
        self.status.set(f"代理已应用：{effective}" if effective else "代理已清除（自动探测）")

    # ---------- 剪贴板自动识别 ----------
    def toggle_clipboard(self):
        self.clip_watch = not self.clip_watch
        self.clip_btn.configure(
            text="剪贴板监听：开" if self.clip_watch else "剪贴板监听：关")
        if self.clip_watch:
            # 开启时读一次当前剪贴板，但只记录、不强制粘贴，
            # 避免把开机前复制的旧内容误加进来；之后复制新网址才会触发。
            self._last_clip = self._clipboard_text()
            self.status.set("剪贴板监听已开启：复制链接后会自动粘贴到网址框（每行一个）")
        else:
            self.status.set("剪贴板监听已关闭")

    def _clipboard_text(self):
        try:
            return self.root.clipboard_get()
        except Exception:
            return ""

    def _poll_clipboard(self):
        try:
            if self.clip_watch:
                txt = self._clipboard_text()
                # 仅当内容变化、且非空时处理
                if txt and txt != self._last_clip:
                    self._last_clip = txt
                    self._add_clip_urls(txt)
        except Exception:
            pass
        self.root.after(800, self._poll_clipboard)

    def _add_clip_urls(self, text):
        """从剪贴板文本中提取网址，逐行追加到网址框，自动去重。"""
        # 整段网页源码不要拆成几十条网址塞进网址框；提示粘到源码区
        head = (text or "")[:3000].lower()
        if "<!doctype" in head or "<html" in head or "<head" in head:
            self.status.set("剪贴板是网页源码：请粘贴到「粘贴网页源码」框")
            return
        # v1.3.0：ffdl: 载荷自动送入源码框，扫描时走专用解析管线
        if HAS_FFDL and FFDL.FFDL_PREFIX_RE.match((text or "").strip()):
            self.src_text.delete("1.0", "end")
            self.src_text.insert("1.0", text.strip())
            self.status.set("剪贴板检测到 ffdl: 载荷，已放入源码框，点「扫描」解析")
            return
        # 取已存在的网址集合用于去重
        existing = {u.strip() for u in self.url_text.get("1.0", "end").splitlines() if u.strip()}
        found = []
        for raw in text.splitlines():
            for m in re.finditer(r"https?://[^\s\"'<>]+", raw.strip(), re.I):
                u = m.group(0).rstrip(".,;)），。")
                # 只接受看起来像网页链接的（去掉明显是视频直链的可由后续扫描处理）
                if u and u not in found and u not in existing:
                    found.append(u)
        if not found:
            return
        # 追加到文本框末尾，保证一行一个。
        # 注意：Text 组件末尾本身带一个换行（"end-1c" 才是真实内容），
        # 所以插入时只在需要时补一个前导换行，绝不在末尾再加 "\n"，否则每次都会多出空行。
        cur = self.url_text.get("1.0", "end-1c")
        prefix = "\n" if cur and not cur.endswith("\n") else ""
        self.url_text.insert("end", prefix + "\n".join(found))
        self.url_text.see("end")
        self._update_rescan_state()
        self.status.set(f"剪贴板：已自动粘贴 {len(found)} 个网址（重复已跳过）")

    def pick_lp(self):
        p = filedialog.askopenfilename(title="选择 lightpanda.exe",
                                       filetypes=[("lightpanda", "lightpanda.exe"), ("all", "*.*")])
        if p:
            # Windows 下 Tk 对话框返回 "/" 分隔路径，统一成系统标准的 "\"
            self.lp_var.set(os.path.normpath(p))

    def pick_dir(self):
        d = filedialog.askdirectory(title="选择下载文件夹")
        if d:
            # Windows 下 Tk 对话框返回 "E:/2" 这类正斜杠路径，统一成 "E:\2"
            norm = os.path.normpath(d)
            self.outdir.set(norm)
            save_download_dir(norm)

    def _get_outdir(self):
        """读取并规范化下载目录；手输正斜杠时也会同步回输入框并记住。"""
        raw = self.outdir.get().strip()
        if not raw:
            return ""
        norm = os.path.normpath(raw)
        if norm != raw:
            self.outdir.set(norm)
        save_download_dir(norm)
        return norm

    def toggle_sel(self, event):
        iid = self.tree.identify_row(event.y)
        col = self.tree.identify_column(event.x)
        if not iid:
            return
        idx = int(iid) - 1
        # 状态列（第7列 #7）点击失败项 -> 重新解析并下载
        if col == "#7" and 0 <= idx < len(self.items) and self.items[idx].get("status") == "失败":
            self.retry_one(idx)
            return "break"
        if col != "#1":
            return
        self.items[idx]["selected"] = not self.items[idx]["selected"]
        self._refresh_tree()
        return "break"

    def _on_tree_motion(self, event):
        """鼠标移到失败项的状态单元格时变成手型，提示可点击重试。"""
        iid = self.tree.identify_row(event.y)
        col = self.tree.identify_column(event.x)
        if iid and col == "#7":
            idx = int(iid) - 1
            if 0 <= idx < len(self.items) and self.items[idx].get("status") == "失败":
                self.tree.configure(cursor="hand2")
                return
        self.tree.configure(cursor="")

    def on_select(self, event):
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0]) - 1
        if 0 <= idx < len(self.items):
            self._show_cover(self.items[idx])

    def open_saved_video(self, it):
        """调用系统默认播放器打开已下载成功的 MP4（双击与右键共用）。"""
        if it.get("status") != "成功":
            self.status.set("该项尚未下载成功，无法打开")
            return
        path = it.get("saved_path", "")
        if not path or not os.path.isfile(path):
            self.status.set("找不到已下载的文件，可能已被移动或删除")
            return
        try:
            os.startfile(path)   # Windows：用系统默认关联程序打开
            self.status.set(f"已用系统播放器打开：{os.path.basename(path)}")
        except Exception as e:
            # 非 Windows 或 startfile 失败时退回 xdg-open / open
            try:
                if sys.platform == "darwin":
                    subprocess.Popen(["open", path])
                else:
                    subprocess.Popen(["xdg-open", path])
                self.status.set(f"已用系统播放器打开：{os.path.basename(path)}")
            except Exception:
                self.status.set(f"打开失败：{e}")

    def on_double_click(self, event):
        """双击列表项：已下载成功则用系统默认播放器打开。"""
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        idx = int(iid) - 1
        if 0 <= idx < len(self.items):
            self.open_saved_video(self.items[idx])

    # ---------- 列表右键菜单 ----------
    def _build_context_menu(self):
        self.ctx_menu = tk.Menu(self.root, tearoff=0)
        self.ctx_items = {}
        for key, label, cmd in (
            ("open", "打开文件", self.ctx_open_file),
            ("pause", "暂停下载", self.ctx_pause),
            ("resume", "继续下载", self.ctx_resume),
            ("stop", "停止下载", self.ctx_stop),
            ("redownload", "重新下载", self.ctx_redownload),
        ):
            self.ctx_menu.add_command(label=label, command=cmd)
            self.ctx_items[key] = self.ctx_menu.index("end")
        self.ctx_menu.add_separator()
        self.ctx_menu.add_command(label="复制来源网页链接", command=self.ctx_copy_source)
        self.ctx_items["copy_source"] = self.ctx_menu.index("end")
        self._ctx_idx = -1

    def show_context_menu(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        idx = int(iid) - 1
        if not (0 <= idx < len(self.items)):
            return
        self._ctx_idx = idx
        self.tree.selection_set(iid)
        it = self.items[idx]
        st = it.get("status", "")
        ctrl = it.get("ctrl")
        path = it.get("saved_path", "")
        # 按当前状态启用/禁用，保证操作逻辑自洽
        can_open = (st == "成功" and bool(path) and os.path.isfile(path))
        can_pause = (st in ("下载中", "重试中") and ctrl is not None and not ctrl.is_paused()
                     and not ctrl.is_stopped())
        can_resume = (st == "已暂停" and ctrl is not None and not ctrl.is_stopped())
        can_stop = (st in ("下载中", "重试中", "已暂停") and ctrl is not None
                    and not ctrl.is_stopped())
        can_redown = (st in ("成功", "失败", "已停止", "") and not self.dl_stop.is_set())
        can_copy = bool(str(it.get("source", "")).strip())
        for key, ok in (("open", can_open), ("pause", can_pause), ("resume", can_resume),
                        ("stop", can_stop), ("redownload", can_redown),
                        ("copy_source", can_copy)):
            self.ctx_menu.entryconfigure(self.ctx_items[key],
                                         state="normal" if ok else "disabled")
        try:
            self.ctx_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.ctx_menu.grab_release()

    def _ctx_item(self):
        idx = self._ctx_idx
        if 0 <= idx < len(self.items):
            return idx, self.items[idx]
        return -1, None

    def ctx_open_file(self):
        _, it = self._ctx_item()
        if it is not None:
            self.open_saved_video(it)

    def ctx_pause(self):
        idx, it = self._ctx_item()
        if it is None:
            return
        ctrl = it.get("ctrl")
        if it.get("status") not in ("下载中", "重试中") or ctrl is None:
            return
        ctrl.pause()
        it["status"] = "已暂停"
        self._refresh_tree()
        self.status.set(f"已暂停第 {idx + 1} 项：{it.get('title', '')[:36]}")

    def ctx_resume(self):
        idx, it = self._ctx_item()
        if it is None:
            return
        ctrl = it.get("ctrl")
        if it.get("status") != "已暂停" or ctrl is None:
            return
        ctrl.resume()
        it["status"] = "下载中"
        self._refresh_tree()
        self.status.set(f"继续下载第 {idx + 1} 项：{it.get('title', '')[:36]}")

    def ctx_stop(self):
        idx, it = self._ctx_item()
        if it is None:
            return
        ctrl = it.get("ctrl")
        if it.get("status") not in ("下载中", "重试中", "已暂停") or ctrl is None:
            return
        ctrl.stop()
        it["status"] = "已停止"
        self._refresh_tree()
        self.status.set(f"已停止第 {idx + 1} 项：{it.get('title', '')[:36]}")

    def ctx_redownload(self):
        idx, it = self._ctx_item()
        if it is None or it.get("status") in ("下载中", "重试中", "已暂停"):
            return
        outdir = self._get_outdir()
        if not outdir:
            messagebox.showwarning("提示", "请先选择下载文件夹")
            return
        os.makedirs(outdir, exist_ok=True)
        lp = self.lp_var.get().strip()
        ff = self.ff_var.get().strip()
        if not os.path.isfile(ff):
            ff = find_ffmpeg() or ""
        ctrl = TaskControl(self.dl_stop)
        t = threading.Thread(target=self._redownload_worker,
                             args=(it, outdir, lp, ff, idx, ctrl), daemon=True)
        ctrl.thread = t
        it["ctrl"] = ctrl
        it["selected"] = True
        it["status"] = "下载中"
        it.pop("saved_path", None)
        self._refresh_tree()
        self.status.set(f"重新下载第 {idx + 1} 项：{it.get('title', '')[:36]}")
        t.start()

    @staticmethod
    def _set_clipboard_text(text):
        """写入系统剪贴板；Windows 下直写 Win32 剪贴板，确保程序退出后仍保留。"""
        if sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                user32.OpenClipboard.argtypes = [wintypes.HWND]
                user32.OpenClipboard.restype = wintypes.BOOL
                user32.EmptyClipboard.argtypes = []
                user32.EmptyClipboard.restype = wintypes.BOOL
                user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
                user32.SetClipboardData.restype = wintypes.HANDLE
                user32.CloseClipboard.argtypes = []
                user32.CloseClipboard.restype = wintypes.BOOL
                kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
                kernel32.GlobalAlloc.restype = wintypes.HANDLE
                kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
                kernel32.GlobalLock.restype = ctypes.c_void_p
                kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
                kernel32.GlobalUnlock.restype = wintypes.BOOL
                data = (text + "\0").encode("utf-16-le")
                hmem = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
                if not hmem:
                    raise OSError("GlobalAlloc failed")
                ptr = kernel32.GlobalLock(hmem)
                if not ptr:
                    raise OSError("GlobalLock failed")
                try:
                    ctypes.memmove(ptr, data, len(data))
                finally:
                    kernel32.GlobalUnlock(hmem)
                if not user32.OpenClipboard(None):
                    raise OSError("OpenClipboard failed")
                try:
                    user32.EmptyClipboard()
                    if not user32.SetClipboardData(13, hmem):  # CF_UNICODETEXT
                        raise OSError("SetClipboardData failed")
                    hmem = None  # 所有权已交给系统，不要释放
                finally:
                    user32.CloseClipboard()
                return True
            except Exception:
                pass
        return False

    def ctx_copy_source(self):
        """复制该视频对应的来源网页链接（任何下载状态下均可复制）。"""
        _, it = self._ctx_item()
        if it is None:
            return
        url = str(it.get("source", "")).strip()
        if not url:
            self.status.set("该项没有可复制的来源网页链接")
            return
        if not self._set_clipboard_text(url):
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(url)
                self.root.update_idletasks()
            except Exception as e:
                self.status.set(f"复制失败：{e}")
                return
        # 避免剪贴板自动监听把刚复制的来源链接误当作新网址回填到输入框
        self._last_clip = url
        self.status.set(f"已复制来源网页链接：{url[:80]}")

    def _redownload_worker(self, it, outdir, lp_path, ff, idx, ctrl):
        seq = it.get("no", idx + 1)
        ok = self._download_one(it, outdir, ff, seq, lp_path,
                                f"重下{idx + 1}", ctrl=ctrl, overwrite=True)
        self.msg_q.put(("retry_done", f"第 {idx + 1} 项重新下载{'成功' if ok else '失败'}："
                                      f"{it.get('title', '')[:36]}"))

    def select_all(self, val):
        for it in self.items:
            it["selected"] = val
        self._refresh_tree()

    def _refresh_tree(self):
        self.tree.delete(*self.tree.get_children())
        for i, it in enumerate(self.items, 1):
            status = it.get("status", "")
            if status == "成功":
                st_txt, tag = "✓ 成功", "ok"
            elif status == "失败":
                st_txt, tag = "失败·点击重试", "fail"
            elif status == "已暂停":
                st_txt, tag = "已暂停", "paused"
            elif status == "已停止":
                st_txt, tag = "已停止", "stopped"
            elif status == "重试中" or status == "下载中":
                st_txt, tag = "下载中…", "running"
            else:
                st_txt, tag = "待下载", ""
            self.tree.insert("", "end", iid=str(i), tags=(tag,) if tag else (), values=(
                "✓" if it["selected"] else "☐", i, it.get("title", "")[:40],
                it.get("duration_str", "--:--"), it.get("resolution", "") or "--",
                it["source"], st_txt))
        sel = sum(1 for it in self.items if it["selected"])
        ok = sum(1 for it in self.items if it.get("status") == "成功")
        fail = sum(1 for it in self.items if it.get("status") == "失败")
        extra = f"，成功 {ok}，失败 {fail}" if (ok or fail) else ""
        self.count_var.set(f"共 {len(self.items)} 个视频，已选 {sel}{extra}")

    def _show_cover(self, it):
        path = it.get("thumb")
        if path and os.path.isfile(path):
            try:
                img = Image.open(path).convert("RGB")
                # 等比缩放到预览框内（支持放大旧的小缓存图）
                fw, fh = COVER_FIT
                sc = min(fw / img.width, fh / img.height, 2.5)
                nw, nh = max(1, int(img.width * sc)), max(1, int(img.height * sc))
                if (nw, nh) != img.size:
                    img = img.resize((nw, nh), Image.LANCZOS)
                self._cur_thumb = ImageTk.PhotoImage(img)
                self.cover_lbl.configure(image=self._cur_thumb, text="")
            except Exception:
                self.cover_lbl.configure(image="", text="封面加载失败")
        else:
            self.cover_lbl.configure(image="", text="（无封面 / 探测中…）")
        self.cover_title.set(it.get("title", "")[:60])
        res = it.get("resolution", "") or "--"
        self.cover_meta.set(f"时长 {it.get('duration_str', '--:--')}   |   分辨率 {res}   |   格式 {it.get('fmt', 'MP4')}")

    def log(self, s):
        self.msg_q.put(("log", s))

    def _drain_queue(self):
        try:
            while True:
                m = self.msg_q.get_nowait()
                kind = m[0]
                if kind == "refresh":
                    self._refresh_tree()
                elif kind == "log":
                    self.status.set(m[1])
                elif kind == "meta":
                    idx, dur, thumb, fmt = m[1], m[2], m[3], m[4]
                    if 0 <= idx < len(self.items):
                        self.items[idx]["duration"] = dur
                        self.items[idx]["duration_str"] = fmt_duration(dur)
                        self.items[idx]["thumb"] = thumb
                        self.items[idx]["fmt"] = fmt
                    self._refresh_tree()
                    # 若当前正预览这一项，刷新预览
                    sel = self.tree.selection()
                    if sel and int(sel[0]) - 1 == idx:
                        self._show_cover(self.items[idx])
                elif kind == "progress":
                    done, total, tag = m[1], m[2], (m[3] if len(m) > 3 else 0)
                    self._prog_by_task[tag] = (done, total)
                    # 多任务聚合：各任务完成比例取平均；总进度条表示整体百分比
                    n = max(len(self._prog_by_task), 1)
                    pct = sum(min(d / max(t, 1), 1.0) for d, t in self._prog_by_task.values()) / n
                    self.prog["maximum"] = 100
                    self.prog["value"] = int(pct * 100)
                    if tag:
                        self.status.set(f"第{tag}个：分片 {done}/{total}（{int(done*100/max(total,1))}%）｜"
                                        f"整体约 {int(pct*100)}%，共 {n} 个并行下载中…")
                    else:
                        self.status.set(f"下载分片 {done}/{total}（{int(done*100/max(total,1))}%），请耐心等待…")
                elif kind == "done":
                    self.dl_btn.configure(state="normal")
                    self.cancel_btn.configure(state="disabled")
                    self.prog["value"] = 100
                    self._prog_by_task.clear()
                    self.status.set(m[1])
                    messagebox.showinfo("完成", m[1])
                elif kind == "retry_done":
                    # 单项重试完成：只更新状态栏，不弹完成框（避免打断）
                    self.status.set(m[1])
                elif kind == "url_result":
                    self._mark_url_result(m[1], m[2], m[3] if len(m) > 3 else "")
                elif kind == "scan_done":
                    self.scanning = False
                    self.scan_btn.configure(state="normal")
                    self._update_rescan_state()
        except queue.Empty:
            pass
        self.root.after(100, self._drain_queue)

    # ---------- scan ----------
    def _failed_urls(self):
        """从网址框读取当前标记失败或已知识别失败的网址（去重保序）。"""
        lines = self.url_text.get("1.0", "end").splitlines()
        out, seen = [], set()
        for i, line in enumerate(lines, 1):
            u = line.strip()
            if not u or u in seen:
                continue
            marked = "fail" in self.url_text.tag_names(f"{i}.0")
            known_fail = self.url_results.get(u) is False
            if marked or known_fail:
                seen.add(u)
                out.append(u)
        return out

    def _update_rescan_state(self):
        failed = self._failed_urls()
        self.rescan_btn.configure(state="normal" if failed and not self.scanning else "disabled")
        self.fail_var.set(f"识别失败 {len(failed)} 个（已标红）" if failed else "")

    def _mark_url_result(self, page, ok, hint=""):
        """按识别结果更新网址框对应行的红色标记；失败原因同时回显到状态栏。"""
        if not page:
            return
        self.url_results[page] = bool(ok)
        for i, line in enumerate(self.url_text.get("1.0", "end").splitlines(), 1):
            if line.strip() == page:
                s, e = f"{i}.0", f"{i}.end"
                if ok:
                    self.url_text.tag_remove("fail", s, e)
                else:
                    self.url_text.tag_add("fail", s, e)
        self._update_rescan_state()
        if not ok and hint:
            self.status.set(f"识别失败（{page[:48]}）：{hint[:140]}")

    def _clear_url_marks(self):
        self.url_text.tag_remove("fail", "1.0", "end")
        self.url_results.clear()
        self._update_rescan_state()

    def clear_urls(self):
        self.url_text.delete("1.0", "end")
        self._clear_url_marks()

    def _start_scan_thread(self, tasks, lp, append=False):
        self.scanning = True
        self.scan_btn.configure(state="disabled")
        self.rescan_btn.configure(state="disabled")
        self.scan_stop.clear()

        def _run():
            try:
                self._scan_worker(tasks, lp, append)
            finally:
                self.msg_q.put(("scan_done",))

        threading.Thread(target=_run, daemon=True).start()

    def start_scan(self):
        if self.scanning:
            messagebox.showinfo("提示", "正在扫描中，请稍候")
            return
        urls = [u.strip() for u in self.url_text.get("1.0", "end").splitlines() if u.strip()]
        pasted = self.src_text.get("1.0", "end").strip()
        if not urls and not pasted:
            messagebox.showwarning("提示", "请至少输入一个网址，或在源码区粘贴网页源码")
            return
        # 每项为 (页面地址, 粘贴的源码)；粘贴源码优先，其次本地 HTML 文件，最后走浏览器
        tasks = [("", pasted)] if pasted else []
        tasks.extend((u, "") for u in urls)
        lp = self.lp_var.get().strip()
        # 只有确实需要访问网页时才要求 lightpanda.exe
        need_browser = any(not src and not is_local_source(page) for page, src in tasks)
        if need_browser and (not lp or not os.path.isfile(lp)):
            messagebox.showerror("错误", "未找到 lightpanda.exe，请手动指定路径")
            return
        self.items = []
        self._refresh_tree()
        self._clear_url_marks()
        self._start_scan_thread(tasks, lp, append=False)

    def rescan_failed(self):
        """只重新识别标红的失败网址，识别到的视频追加到现有列表。"""
        if self.scanning:
            return
        failed = self._failed_urls()
        if not failed:
            messagebox.showinfo("提示", "没有识别失败的网址")
            return
        lp = self.lp_var.get().strip()
        need_browser = any(not is_local_source(p) for p in failed)
        if need_browser and (not lp or not os.path.isfile(lp)):
            messagebox.showerror("错误", "未找到 lightpanda.exe，请手动指定路径")
            return
        self.log(f"重新识别 {len(failed)} 个失败网址…")
        self._start_scan_thread([(u, "") for u in failed], lp, append=True)

    def _scan_one(self, n, total, page, pasted_html, lp):
        """分析单个网址/源码，返回 (ok, pairs, title, og, source_ref, metas)。
        只在工作线程中调用，不直接修改 self.items；封面探测结果随返回值交给
        _scan_worker 在锁内统一追加，保证多路并发时编号与列表一致。
        """
        pfx = f"[{n}] " if total > 1 else "  "
        sublog = lambda s: self.log(pfx + s)
        label = "粘贴的网页源码" if pasted_html else page
        self.log(f"{pfx}扫描 {n}/{total}: {label}")
        title, og, source_ref, metas = "", None, "", []
        # v1.3.0：粘贴源码框/剪贴板里如果是 ffdl: 载荷，走独立解析管线
        # 注意：网页源码开头偶尔混入截断的 ffdl: 残段，含 HTML 标签时仍按网页解析
        _stripped = pasted_html.strip() if pasted_html else ""
        _is_html = bool(re.search(r"<!doctype|<html[\s>]|<head[\s>]", _stripped[:3000], re.I))
        if pasted_html and HAS_FFDL and not _is_html and FFDL.FFDL_PREFIX_RE.match(_stripped):
            res = FFDL.parse_ffdl(pasted_html)
            title, og, source_ref = ("ffdl 解析结果", None, "")
            if res["ok"]:
                pairs = [(u, "", True) for u in res["videos"]]
                sublog(f"ffdl 解析成功（{res['kind']}）：{len(pairs)} 条视频链接")
            else:
                diag = res.get("diag") or {}
                hint = ("高熵密文，需密钥或来源页面 JS 才能解密"
                        if res["kind"] == "encrypted" else "未含可识别的视频链接")
                sublog(f"ffdl 未能解出视频：{hint}"
                       + (f"（熵={diag.get('entropy')}，长度={diag.get('length')}）" if diag else ""))
                if diag and diag.get("report"):
                    sublog("  " + diag["report"].replace("\n", "\n  "))
                self.msg_q.put(("url_result", page, False))
                return False, [], title, og, source_ref, []
        else:
            if pasted_html:
                html = pasted_html
                err = "" if html else "源码为空"
                source_ref = page_source_url(html, "")
                sublog(f"源码 {len(html)} 字符，来源：{source_ref or '未识别（按相对路径处理）'}")
            elif is_local_source(page):
                html = load_local_html(page)
                err = "" if html else "本地 HTML 文件读取失败"
                source_ref = page_source_url(html, page)
                if source_ref != page:
                    sublog(f"从源码还原页面地址: {source_ref}")
            else:
                html, err = fetch_html(lp, page)
                # 站群 301 轮换域名后，用最终地址做 Referer/来源链接
                source_ref = (LAST_FETCH_INFO.get(page, {}).get("final_url") or page)
                if err and any(k in err for k in ("PoW", "失败", "超时", "兜底", "阻断", "通关", "重定向")):
                    sublog(err)
            if not html:
                sublog(f"失败: {err}")
                self.msg_q.put(("url_result", page, False, err))
                return False, [], "", None, page, []
            title, og = extract_page_meta(html)
            vids = extract_videos(html, source_ref)
            pairs = select_video_variants(vids, source_ref, log=sublog)
            if not pairs and any(k in html for k in ("付费视频解锁", "帖子付费解锁", "paidInfoError")):
                sublog("页面视频需登录/付费解锁，源码中无播放地址（非识别程序故障）")
            sublog(f"发现 {len(pairs)} 个视频（原始 {len(vids)} 条），网页标题：{title[:36]}")
        self.msg_q.put(("url_result", page, bool(pairs)))
        for vi, (v, res_label, sel_default) in enumerate(pairs, 1):
            tag = hashlib.md5(v.encode("utf-8")).hexdigest()[:12]
            vt = title if len(pairs) == 1 else f"{title} [{vi}]"
            sublog(f"探测封面 {vi}: {vt[:30]}" + (f"（{res_label}）" if res_label else ""))
            metas.append(probe_video(v, source_ref, og, tag))
        return True, pairs, title, og, source_ref, metas

    def _scan_worker(self, tasks, lp, append=False):
        """以最多 SCAN_WORKERS 路并行识别网址，完成后统一追加列表与封面元数据。"""
        added = 0
        lock = threading.Lock()
        total = len(tasks)
        self.log(f"开始识别 {total} 项（最多 {SCAN_WORKERS} 路并行）")
        with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as ex:
            futs = [ex.submit(self._scan_one, n, total, page, src, lp)
                    for n, (page, src) in enumerate(tasks, 1)]
            for fut in as_completed(futs):
                try:
                    ok, pairs, title, og, source_ref, metas = fut.result()
                except Exception as e:
                    self.log(f"  扫描异常: {e}")
                    continue
                if not pairs:
                    continue
                with lock:
                    for vi, (v, res_label, sel_default) in enumerate(pairs, 1):
                        tag = hashlib.md5(v.encode("utf-8")).hexdigest()[:12]
                        vt = title if len(pairs) == 1 else f"{title} [{vi}]"
                        it = {"url": v, "source": source_ref, "title": vt, "selected": sel_default,
                              "resolution": res_label,
                              "duration": 0, "duration_str": "--:--", "thumb": None,
                              "tag": tag, "og": og, "fmt": "MP4",
                              "status": "", "no": len(self.items) + 1}
                        self.items.append(it)
                        idx = len(self.items) - 1
                        self.msg_q.put(("refresh",))
                        dur, thumb = metas[vi - 1]
                        is_m3u8 = v.lower().split("?")[0].endswith(".m3u8")
                        fmt_label = ("HLS→MP4" if is_m3u8 else
                                     ("MP4" if v.lower().split("?")[0].endswith(".mp4") else "转MP4"))
                        self.msg_q.put(("meta", idx, dur, thumb, fmt_label))
                        added += 1
        if append:
            self.log(f"重新识别完成，新增 {added} 个视频，列表共 {len(self.items)} 个")
        else:
            self.log(f"扫描完成，共 {len(self.items)} 个视频（封面/时长已就绪）")

    # ---------- download ----------
    def start_download(self):
        sel = [it for it in self.items if it["selected"]]
        if not sel:
            messagebox.showwarning("提示", "请先勾选至少一个视频")
            return
        outdir = self._get_outdir()
        if not outdir:
            messagebox.showwarning("提示", "请选择下载文件夹")
            return
        os.makedirs(outdir, exist_ok=True)
        try:
            workers = max(1, min(50, int(self.concurrent_var.get())))
        except (ValueError, tk.TclError):
            workers = 3
        workers = min(workers, len(sel))
        self._prog_by_task.clear()
        self.dl_stop.clear()
        self.dl_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.status.set(f"开始下载 {len(sel)} 个视频（同时 {workers} 个）并转换为 MP4，请耐心等待…")
        lp = self.lp_var.get().strip()
        ff = self.ff_var.get().strip()
        if not os.path.isfile(ff):
            ff = find_ffmpeg() or ""
        threading.Thread(target=self._dl_worker,
                         args=(sel, outdir, lp, ff, workers), daemon=True).start()

    def cancel_download(self):
        self.dl_stop.set()
        # 唤醒所有暂停中的单项任务，使它们检查全局停止并退出
        for it in self.items:
            ctrl = it.get("ctrl")
            if ctrl is not None:
                ctrl.stop()
        self.status.set("正在取消下载…")
        self.cancel_btn.configure(state="disabled")

    def _download_one(self, it, outdir, ff, seq, lp_path, label, force_refresh=False,
                      ctrl=None, overwrite=False):
        """下载单个视频并写回状态。返回 True/False。
        seq 用 item 的全局序号（no），保证重试与首次下载文件名一致；
        force_refresh=True 时先重新解析网页拿最新链接再下载（供失败重试用）；
        ctrl 为该任务独立控制（暂停/继续/停止），None 时新建；
        overwrite=True 时覆盖已有同名 MP4（供右键"重新下载"）。"""
        qtag = TaggedQueue(self.msg_q, seq)
        title = it.get("title", "")
        url = it["url"]
        if ctrl is None:
            ctrl = TaskControl(self.dl_stop)
        it["ctrl"] = ctrl
        it["status"] = "下载中"
        it.pop("saved_path", None)
        self.msg_q.put(("refresh",))
        self.msg_q.put(("log", f"[{label}] 开始下载: {title[:42]}"))

        res = it.get("resolution", "")
        name = safe_filename_from_title(f"{title} {res}".strip(), url, seq)
        final = os.path.join(outdir, name)
        if os.path.exists(final):
            if overwrite:
                try:
                    os.remove(final)
                except OSError:
                    pass
            else:
                final = os.path.join(outdir, f"{os.path.splitext(name)[0]}_{seq}.mp4")

        def do_download(u):
            is_m3u8 = u.lower().split("?")[0].endswith(".m3u8")
            if is_m3u8:
                raw = download_m3u8(u, final, it["source"], qtag, ctrl)
            else:
                ext = os.path.splitext(urlparse(u).path)[1].lower() or ".mp4"
                raw = os.path.join(outdir, f"_tmp_{seq}{ext}")
                download_direct(u, raw, it["source"], qtag, ctrl)
            return convert_to_mp4(raw, final, ff)

        try:
            # 重试：主动重新解析来源网页，拿到最新视频链接（签名/地址可能已变）
            if force_refresh:
                fresh = refresh_video_url(it["source"], url, lp_path)
                if fresh and fresh != url:
                    self.msg_q.put(("log", f"[{label}] 重新解析到新链接，开始下载"))
                    url = fresh
                    it["url"] = fresh
                else:
                    self.msg_q.put(("log", f"[{label}] 链接未变化，直接重试"))
            try:
                out = do_download(url)
            except (urllib.error.HTTPError, OSError) as e:
                code = getattr(e, "code", None)
                if code in (403, 404, 410):
                    self.msg_q.put(("log", f"[{label}] 签名可能过期(HTTP {code})，正在刷新链接…"))
                    fresh = refresh_video_url(it["source"], url, lp_path)
                    if not fresh or fresh == url:
                        raise
                    url = fresh
                    it["url"] = fresh
                    out = do_download(fresh)
                else:
                    raise
            self.msg_q.put(("log", f"[{label}] 已保存: {out}"))
            it["status"] = "成功"
            it["saved_path"] = out   # 供双击/右键用系统默认播放器打开
            it["ctrl"] = None
            self.msg_q.put(("refresh",))
            return True
        except Exception as e:
            if ctrl.is_stopped():
                if self.dl_stop.is_set():
                    self.msg_q.put(("log", f"[{label}] 已取消"))
                    it["status"] = ""  # 全局取消回到待下载
                else:
                    self.msg_q.put(("log", f"[{label}] 已停止"))
                    it["status"] = "已停止"
            else:
                self.msg_q.put(("log", f"[{label}] 失败: {e}"))
                it["status"] = "失败"
            it["ctrl"] = None
            self.msg_q.put(("refresh",))
            return False

    def retry_one(self, idx):
        """点击失败状态单元格：重新解析网页并只重下这一项（不弹完成框）。"""
        if not (0 <= idx < len(self.items)):
            return
        it = self.items[idx]
        if it.get("status") != "失败":
            return
        outdir = self._get_outdir()
        if not outdir:
            messagebox.showwarning("提示", "请先选择下载文件夹")
            return
        os.makedirs(outdir, exist_ok=True)
        lp = self.lp_var.get().strip()
        ff = self.ff_var.get().strip()
        if not os.path.isfile(ff):
            ff = find_ffmpeg() or ""
        self.dl_stop.clear()
        it["selected"] = True
        self._refresh_tree()
        self.status.set(f"正在重新解析并重试第 {idx + 1} 项：{it.get('title', '')[:36]}")
        threading.Thread(target=self._retry_worker,
                         args=(it, outdir, lp, ff, idx), daemon=True).start()

    def _retry_worker(self, it, outdir, lp_path, ff, idx):
        seq = it.get("no", idx + 1)
        ok = self._download_one(it, outdir, ff, seq, lp_path,
                                f"重试{idx + 1}", force_refresh=True)
        self.msg_q.put(("retry_done", f"第 {idx + 1} 项重试{'成功' if ok else '失败'}：{it.get('title', '')[:36]}"))

    def _dl_worker(self, sel, outdir, lp_path, ff, workers=3):
        """按设定的并发数同时下载多个视频；每个任务进度独立打标后聚合显示。"""
        ok = fail = 0
        total = len(sel)

        def run_one(i, it):
            seq = it.get("no", i)
            return self._download_one(it, outdir, ff, seq, lp_path, f"{i}/{total}")

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {pool.submit(run_one, i, it): i for i, it in enumerate(sel, 1)}
            for fu in as_completed(futures):
                try:
                    if fu.result():
                        ok += 1
                    else:
                        fail += 1
                except Exception:
                    fail += 1
        self.msg_q.put(("done", f"下载完成：成功 {ok}，失败 {fail}（均为 MP4）。文件夹：{outdir}"))


def main():
    # 高 DPI 支持（Windows）
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
