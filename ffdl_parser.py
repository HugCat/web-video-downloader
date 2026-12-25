# -*- coding: utf-8 -*-
"""ffdl: 载荷解析与诊断管线（v1.3.0）

设计目标：
1. 对可离线还原的 ffdl: 载荷（明文 URL/JSON、Base64 嵌套、gzip/zlib/lzma/bz2、
   单字节或重复密钥 XOR、已知密钥的 AES-CBC/CTR/ECB）自动提取视频链接；
2. 对现代强加密载荷给出可验证的密码学诊断，避免界面静默"识别 0 个视频"；
3. 支持从来源网页源码启发式提取十六进制密钥/IV，或由用户手动填入 key[:iv]，
   解密成功后走同一套视频链接提取逻辑。

纯离线无法破解高熵密文；本模块不假装能解，而是明确区分"可解"与"需要密钥"。
"""
import base64
import bz2
import collections
import gzip
import hashlib
import json
import lzma
import math
import re
import zlib
from urllib.parse import urlparse

try:
    from Crypto.Cipher import AES
    HAS_AES = True
except ImportError:
    HAS_AES = False

VIDEO_EXT = (".mp4", ".m4v", ".webm", ".mkv", ".avi", ".mov", ".flv",
             ".wmv", ".mpg", ".mpeg", ".ts", ".m3u8")
FFDL_PREFIX_RE = re.compile(r"^\s*ffdl\s*:\s*", re.I)
B64_CLEAN_RE = re.compile(r"[\s,;\"'<>]")
URL_RE = re.compile(r"https?://[^\s\"'<>\\]+", re.I)
QUOTED_URL_RE = re.compile(
    r"""["']([^"'\s]*?\.(?:mp4|m4v|webm|mkv|avi|mov|flv|wmv|mpg|mpeg|ts|m3u8)(?:\?[^"'\s]*)?)["']""",
    re.I,
)
HEX32_RE = re.compile(r"\b[0-9a-fA-F]{32}\b")
HEX16_RE = re.compile(r"\b[0-9a-fA-F]{16}\b")
HEX48_RE = re.compile(r"\b[0-9a-fA-F]{48}\b")
HEX64_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")


def entropy(data):
    """香农熵（bit/byte）。"""
    if not data:
        return 0.0
    n = len(data)
    return -sum((v / n) * math.log2(v / n) for v in collections.Counter(data).values())


def chi2_uniform(data):
    """与均匀分布的卡方统计量（df=255，真随机期望约 255）。"""
    if not data:
        return 0.0
    cnt = collections.Counter(data)
    exp = len(data) / 256.0
    return sum((cnt.get(i, 0) - exp) ** 2 / exp for i in range(256))


def index_of_coincidence(data):
    """重合指数；真随机约 0.003906，单表替换/重复 XOR 会显著升高。"""
    n = len(data)
    if n < 2:
        return 0.0
    return sum(v * (v - 1) for v in collections.Counter(data).values()) / (n * (n - 1))


def dup_block_count(data, blk):
    chunks = [data[i:i + blk] for i in range(0, len(data) - blk + 1, blk)]
    return sum(v - 1 for v in collections.Counter(chunks).values() if v > 1)


def diagnose(data):
    """返回载荷密码学特征与中文结论。"""
    n = len(data)
    ent = entropy(data)
    chi2 = chi2_uniform(data)
    ic = index_of_coincidence(data)
    dups = {b: dup_block_count(data, b) for b in (8, 16, 32, 64)}
    printable = sum(1 for x in data if 32 <= x < 127) / n if n else 0.0
    magic = ""
    for name, sig in (("gzip", b"\x1f\x8b"), ("zlib", b"\x78\x9c"), ("zip", b"PK\x03\x04"),
                      ("png", b"\x89PNG"), ("pdf", b"%PDF"), ("mp4/ftyp", b"ftyp")):
        if data.startswith(sig) or data.find(sig) in (0, 16):
            magic = name
            break
    pkcs7 = 1 <= data[-1] <= 16 and data[-data[-1]:] == bytes([data[-1]]) * data[-1] if n else False
    high_entropy = ent >= 7.6
    random_like = high_entropy and chi2 < 400 and 0.0037 < ic < 0.0042 and not any(dups.values())
    lines = [
        "ffdl 载荷诊断：",
        f"- 解码后长度：{n:,} 字节（16 字节对齐：{'是' if n % 16 == 0 else '否'}，{n // 16} 块）",
        f"- 香农熵：{ent:.4f} bit/byte（上限 8.0）；卡方：{chi2:.1f}（df=255，随机期望≈255）",
        f"- 重合指数：{ic:.6f}（随机≈0.003906）；可打印字符占比：{printable:.1%}",
        f"- 重复块(8/16/32/64B)：{dups[8]}/{dups[16]}/{dups[32]}/{dups[64]}；PKCS#7 填充：{'有' if pkcs7 else '无'}",
        f"- 压缩/文件格式魔数：{magic or '无'}",
    ]
    if random_like:
        lines.append("结论：高熵随机密文（疑似 AES/ChaCha20 等现代对称加密），无法仅凭密文离线还原视频地址。")
        lines.append("      需来源网页 JS 提供的密钥/解密函数，或手动填入十六进制 key[:iv] 后才能解析。")
    elif high_entropy:
        lines.append("结论：高熵但存在结构特征，可尝试来源页面密钥或 XOR/压缩深度探测。")
    else:
        lines.append(f"结论：存在明显文本/结构特征（熵 {ent:.4f}），可尝试离线解码。")
    return {
        "length": n, "entropy": ent, "chi2": chi2, "ic": ic,
        "dup_blocks": dups, "printable": printable, "magic": magic,
        "pkcs7": pkcs7, "random_like": random_like, "report": "\n".join(lines),
    }


def _b64_decode(s):
    """宽松 Base64 解码：标准表 + URL-safe 表 + 补填充 + 去空白。"""
    s = B64_CLEAN_RE.sub("", s)
    if len(s) < 8:
        return None
    candidates = [s]
    if "-" in s or "_" in s:
        candidates.append(s.replace("-", "+").replace("_", "/"))
    for c in candidates:
        pad = "=" * ((-len(c)) % 4)
        for chunk in (c + pad, c.rstrip("=") + pad):
            for validate in (True, False):
                try:
                    out = base64.b64decode(chunk, validate=validate)
                    if out:
                        return out
                except Exception:
                    continue
    return None


def _text_from_bytes(data):
    for enc in ("utf-8", "gb18030", "utf-16"):
        try:
            return data.decode(enc)
        except Exception:
            continue
    return None


def _is_mostly_text(data):
    if not data:
        return False
    sample = data[:4096]
    printable = sum(1 for x in sample if 32 <= x < 127 or x in (9, 10, 13))
    return printable / len(sample) > 0.85


def extract_links(data, base_url=""):
    """从字节或文本中提取视频链接与全部候选 http(s) 链接。"""
    from urllib.parse import urljoin
    text = _text_from_bytes(data) if isinstance(data, (bytes, bytearray)) else (data or "")
    if not text:
        return [], []
    all_urls, videos = [], []

    def add(u):
        u = u.strip().replace("\\/", "/").replace("\\u002F", "/")
        u = u.rstrip(".,;)），。\"'")
        if not u or u in all_urls:
            return
        if u.startswith("//"):
            u = "https:" + u
        elif not re.match(r"^https?://", u, re.I) and base_url:
            u = urljoin(base_url, u)
        if re.match(r"^https?://", u, re.I):
            all_urls.append(u)
            if urlparse(u).path.lower().endswith(VIDEO_EXT) and u not in videos:
                videos.append(u)

    for m in URL_RE.finditer(text):
        add(m.group(0))
    for m in QUOTED_URL_RE.finditer(text):
        add(m.group(1))
    # 纯 JSON 字符串数组 / 对象（如 ["https://...m3u8"]）
    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        try:
            obj = json.loads(stripped)
            stack = [obj]
            while stack:
                cur = stack.pop()
                if isinstance(cur, str):
                    add(cur)
                elif isinstance(cur, dict):
                    stack.extend(cur.values())
                elif isinstance(cur, list):
                    stack.extend(cur)
        except Exception:
            pass
    # M3U8 明文行
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and re.match(r"^https?://", line, re.I):
            add(line)
    return videos, all_urls


def try_decompress(data):
    """尝试 gzip/zlib/lzma/bz2（含前导 IV/头偏移 0..32）。"""
    out = []
    if len(data) < 24:
        return out
    for off in range(0, min(33, max(1, len(data) - 8))):
        chunk = data[off:]
        for fn in (gzip.decompress, zlib.decompress, lzma.decompress, bz2.decompress):
            try:
                r = fn(chunk)
                if len(r) > 16 and r != data:
                    out.append((fn.__module__ + "." + fn.__name__, off, r))
            except Exception:
                continue
        if off == 0:
            continue
    return out


def _text_score(data):
    """文本可读性与 URL 命中打分，用于在多个 XOR 候选中选最优。"""
    sample = data[:4096]
    if not sample:
        return 0.0
    printable = sum(1 for x in sample if 32 <= x < 127 or x in (9, 10, 13)) / len(sample)
    alpha = sum(1 for x in sample if 65 <= x <= 90 or 97 <= x <= 122) / len(sample)
    hits = sample.count(b"http") * 0.05 + sample.count(b".com") * 0.05
    return printable * 0.5 + alpha * 0.5 + hits


def try_xor(data):
    """单字节 XOR 与重复密钥 XOR（利用已知明文 'http' 恢复密钥）。"""
    sample = data[:8192]
    res = []
    # 单字节：全部 255 个候选按可读性打分，优先返回最优者
    scored = []
    for k in range(1, 256):
        t = bytes(x ^ k for x in sample)
        printable = sum(1 for x in t if 32 <= x < 127 or x in (9, 10, 13)) / len(sample)
        if printable > 0.85:
            full = bytes(x ^ k for x in data)
            scored.append((_text_score(full), f"xor1:{k:02x}", full))
    scored.sort(key=lambda x: x[0], reverse=True)
    res.extend((label, full) for _, label, full in scored[:6])
    # 重复密钥：IC 找 2..32 长度候选，再按 'http' 定位密钥偏移
    ic = index_of_coincidence(sample)
    if ic > 0.0045:
        key_scores = []
        for kl in range(2, 33):
            avg = sum(index_of_coincidence(sample[i::kl]) for i in range(kl)) / kl
            key_scores.append((avg, kl))
        key_scores.sort(reverse=True)
        for _, kl in key_scores[:4]:
            if kl >= len(sample) // 8:
                continue
            key = bytearray(kl)
            hits = 0
            for pos in range(len(sample) - 4):
                if sample[pos:pos + 4] == b"http":
                    hits += 1
                    for j, ch in enumerate(b"http"):
                        key[(pos + j) % kl] = sample[pos + j] ^ ch
            if hits >= 2 and any(key):
                full = bytes(data[i] ^ key[i % kl] for i in range(len(data)))
                printable = sum(1 for x in full[:4096] if 32 <= x < 127 or x in (9, 10, 13)) / min(4096, len(full))
                if printable > 0.75:
                    res.append((f"xor_repeat:{kl}:{key.hex()}", full))
    return res


def parse_key_spec(spec):
    """解析 key[:iv]，支持 16/24/32 字节十六进制密钥与 16 字节 IV。"""
    if not spec:
        return None, None
    s = spec.strip().replace("0x", "").replace(" ", "")
    if ":" in s:
        k, iv = s.split(":", 1)
    else:
        k, iv = s, ""
    if not re.fullmatch(r"[0-9a-fA-F]+", k) or len(k) not in (32, 48, 64):
        return None, None
    if iv and (not re.fullmatch(r"[0-9a-fA-F]+", iv) or len(iv) != 32):
        return None, None
    return bytes.fromhex(k), (bytes.fromhex(iv) if iv else None)


def try_aes(data, key, iv=None, modes=("cbc", "ctr", "ecb")):
    """用给定密钥尝试常见 AES 模式；只在解出可打印文本/链接时返回。"""
    if not HAS_AES or not key or len(data) < 16:
        return []
    out = []
    for mode in modes:
        try:
            if mode == "cbc":
                iva = iv or data[:16]
                body = data if iv else data[16:]
                if len(body) % 16 or not body:
                    continue
                plain = AES.new(key, AES.MODE_CBC, iva).decrypt(body)
            elif mode == "ctr":
                iva = iv or data[:16]
                plain = AES.new(key, AES.MODE_CTR, nonce=b"", initial_value=iva).decrypt(data[16:] if not iv else data)
            else:
                if len(data) % 16:
                    continue
                plain = AES.new(key, AES.MODE_ECB).decrypt(data)
            if _is_mostly_text(plain) or b"http" in plain[:8192]:
                unpad = plain
                if plain and 1 <= plain[-1] <= 16 and plain[-plain[-1]:] == bytes([plain[-1]]) * plain[-1]:
                    unpad = plain[:-plain[-1]]
                out.append((f"aes-{mode}", unpad))
        except Exception:
            continue
    return out


def extract_key_iv_from_source(html):
    """从来源网页源码启发式收集候选十六进制 key 与 iv。"""
    keys, ivs = [], []
    for pat, bucket in ((HEX32_RE, "both"), (HEX48_RE, "key"), (HEX64_RE, "key")):
        for m in pat.findall(html or ""):
            h = m.lower()
            if bucket == "both":
                if h not in keys:
                    keys.append(h)
                if h not in ivs:
                    ivs.append(h)
            elif h not in keys:
                keys.append(h)
    # CryptoJS / JS 里常见的 aesKey / secret / key 字符串
    for m in re.finditer(r"""(?:aes_?key|secret_?key|decrypt_?key|key)\s*[:=]\s*["']([^"']{16,128})["']""", html or "", re.I):
        v = m.group(1)
        if re.fullmatch(r"[0-9a-fA-F]+", v) and len(v) in (32, 48, 64) and v.lower() not in keys:
            keys.append(v.lower())
        elif len(v) in (16, 24, 32) and v not in keys:
            keys.append(v)
    return keys[:24], ivs[:16]


def _resolve_candidates(data, key_spec="", source_html="", depth=0):
    """递归尝试各类解码，返回 (kind, payload_bytes, notes)。"""
    if depth > 4 or not data:
        return "", None, []
    notes = []
    # 1) 明文文本（必须含可提取链接/JSON，否则继续尝试 XOR、二次 Base64 等变换）
    if _is_mostly_text(data):
        v, u = extract_links(data)
        if v or u or data.lstrip().startswith((b"{", b"[", b"#EXTM3U")):
            return "text", data, notes
    # 2) 压缩
    for name, off, raw in try_decompress(data):
        notes.append(f"{name}@+{off}")
        k, p, sub = _resolve_candidates(raw, key_spec, source_html, depth + 1)
        if k:
            return f"{name}+{k}", p, notes + sub
    # 3) 显式密钥
    key, iv = parse_key_spec(key_spec)
    if key and HAS_AES:
        for mode, plain in try_aes(data, key, iv):
            notes.append(mode)
            k, p, sub = _resolve_candidates(plain, key_spec, source_html, depth + 1)
            if k:
                return f"{mode}+{k}", p, notes + sub
    # 4) 来源页面启发式密钥
    if source_html and HAS_AES:
        keys, ivs = extract_key_iv_from_source(source_html)
        for kk in keys:
            kb = bytes.fromhex(kk) if len(kk) in (32, 48, 64) and re.fullmatch(r"[0-9a-fA-F]+", kk) else kk.encode("utf-8", "ignore")
            if len(kb) not in (16, 24, 32):
                continue
            for ivv in (iv or (bytes.fromhex(ivs[0]) if ivs and re.fullmatch(r"[0-9a-fA-F]+", ivs[0]) else None), None):
                for mode, plain in try_aes(data, kb, ivv, ("cbc", "ecb")):
                    k, p, sub = _resolve_candidates(plain, key_spec, source_html, depth + 1)
                    if k:
                        return f"source-{mode}+{k}", p, notes + sub
    # 5) XOR（先快速过滤候选，避免逐层递归爆炸）
    for label, plain in try_xor(data):
        if b"http" not in plain and b"{" not in plain and b"[" not in plain:
            continue
        notes.append(label)
        k, p, sub = _resolve_candidates(plain, key_spec, source_html, depth + 1)
        if k:
            return f"{label}+{k}", p, notes + sub
    # 6) 二次 Base64
    text = _text_from_bytes(data)
    if text and re.fullmatch(r"[A-Za-z0-9+/=\s_-]{16,}", text):
        raw = _b64_decode(text)
        if raw and raw != data:
            k, p, sub = _resolve_candidates(raw, key_spec, source_html, depth + 1)
            if k:
                return f"b64+{k}", p, notes + sub
    return "", None, notes


def parse_ffdl(text, key_spec="", source_html="", base_url=""):
    """解析 ffdl: 全文；始终返回结果字典，不抛异常。

    返回：
      ok      是否解出视频链接
      kind    成功方式或 'encrypted' / 'invalid' / 'no_video'
      videos  视频链接列表
      urls    全部候选 http(s) 链接
      diag    诊断字典（含 report）
      payload 解码/解密后的字节（用于保存）
      notes   解码链路
    """
    result = {"ok": False, "kind": "invalid", "videos": [], "urls": [],
              "diag": None, "payload": None, "notes": []}
    raw = (text or "").strip()
    if not raw:
        return result
    is_ffdl = bool(FFDL_PREFIX_RE.match(raw))
    b64_part = FFDL_PREFIX_RE.sub("", raw, count=1) if is_ffdl else raw
    # 仅当看起来像 ffdl: 载荷或超长 Base64 串时处理
    if not is_ffdl and (len(b64_part) < 64 or not re.fullmatch(r"[A-Za-z0-9+/=\s_-]+", b64_part)):
        return result
    data = _b64_decode(b64_part)
    if data is None:
        return result
    diag = diagnose(data)
    result["diag"] = diag
    result["payload"] = data
    # 先直接看是否本身就是 URL 文本
    videos, urls = extract_links(data, base_url)
    if videos:
        result.update(ok=True, kind="plain", videos=videos, urls=urls)
        return result
    kind, plain, notes = _resolve_candidates(data, key_spec, source_html)
    result["notes"] = notes
    if kind and plain:
        videos, urls = extract_links(plain, base_url)
        result["payload"] = plain
        result["urls"] = urls
        if videos:
            result.update(ok=True, kind=kind, videos=videos)
            return result
        result["kind"] = "no_video" if urls else kind
        return result
    result["kind"] = "encrypted" if diag["random_like"] else "no_video"
    return result
