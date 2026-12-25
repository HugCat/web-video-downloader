# eh3wn.oixrsybq.cc 无法获取视频链接的原因分析

- 分支：`analysis/eh3wn-no-video`（基于 `main` / `7dc5d37`）
- 目标网址：`https://eh3wn.oixrsybq.cc/archives/200613/`
- 分析日期：2026-12-25
- 项目基线：网页识别下载器 v1.2.1

## 1. 结论摘要

| 问题 | 结论 |
|---|---|
| 为什么识别 0 个视频？ | **站点返回 HTTP 403 的 JS 工作量证明（PoW）反爬挑战页**，不是真实 HTML；下载器不执行 JS，只能拿到 1608 字节的 `Loading` 页 |
| 是网络/代理问题吗？ | **不是**。TLS 与 CONNECT 正常，403 是站点应用层主动返回的挑战 |
| 真实页面里有视频吗？ | **有**，且是标准 DPlayer + HLS 的 m3u8 直链（2 条，上下集） |
| 能不能自动解出？ | **能**。PoW 为纯 SHA-256 暴力求解，本机实测 484 次哈希（0.002 秒）即得通关 Cookie，带 Cookie 重取返回 200 / 138,137 字节 |
| 现有提取器能否解析真实 HTML？ | **能**。`extract_videos()` 在真实 HTML 上准确返回 2 条 m3u8；在 403 挑战页上返回 0 条 |
| 后续障碍 | m3u8 带 `auth_key` 时效签名、AES-128 加密（下载器已支持）；第二条清单本次返回空响应 |

## 2. 复现与实测数据

| 步骤 | 结果 |
|---|---|
| `curl -k -L` 无 Cookie 请求 | `HTTP=403 SIZE=1608`，`<title>Loading</title>` |
| 挑战参数 | `var c="2190078449fad56f1c9635e6"`，难度 `sha256(c+":"+n).slice(0,3)==="000"` |
| 本地求解 | `n = 483`（共 484 次 SHA-256），耗时 0.002 秒 |
| 带 `Cookie: hjv=483` 重取 | `HTTP=200 SIZE=138137`，标题「推特极品御姐奶香婴儿肥 ... \| 海角网」 |
| `extract_videos()` 对 403 页 | 0 条 |
| `extract_videos()` 对真实 HTML | 2 条 m3u8（`hls.wobiuy.cn`，带 `auth_key` 签名） |
| 第 1 条 m3u8 直接请求 | `HTTP=200 SIZE=12106`，`#EXTM3U`，含 `#EXT-X-KEY:METHOD=AES-128,URI="https://tx-vv.doudou520.online/.../crypt.key?auth_key=..."` |
| 第 2 条 m3u8 直接请求 | `HTTP=200 SIZE=0`（空响应，疑似签名失效/限流/需浏览器上下文） |

## 3. 根因：JS 工作量证明（PoW）反爬挑战

403 响应体（1608 字节）内嵌完整 SHA-256 纯 JS 实现和一段自执行逻辑：

```js
(function(){
  var c = "2190078449fad56f1c9635e6", n = 0, r = 0, t = Date.now();
  try {
    var v = (sessionStorage.getItem("hjchn") || "0|0").split("|");
    r = (t - v[1] < 30000) ? +v[0] : 0;
    sessionStorage.setItem("hjchn", (r + 1) + "|" + t);
  } catch(e) {}
  if (r >= 3) {
    document.body.insertAdjacentText("beforeend", "验证失败，请允许 Cookie 后刷新页面");
    return;
  }
  for (; n < 50000000; n++) {
    if (sha256(c + ":" + n).slice(0, 3) === "000") break;
  }
  document.cookie = "hjv=" + n + "; path=/; max-age=86400; SameSite=Lax"
                  + (location.protocol === "https:" ? "; Secure" : "");
  location.reload();
})();
```

机制拆解：
1. 服务端每次返回挑战串 `c`（十六进制随机值）与难度前缀 `000`（前 12 bit 为零，数学期望约 4096 次哈希）。
2. 浏览器端穷举 `n`，找到满足 `sha256(c+":"+n)` 前 3 位为 `000` 的解。
3. 将解写入 Cookie `hjv=<n>`（有效期 86400 秒），然后 `location.reload()` 重新请求同一 URL。
4. 服务端校验 Cookie 后才返回真实页面；同时用 `sessionStorage` 的 `hjchn` 限制 30 秒内最多 3 次挑战，防止暴力刷新。
5. `<noscript>请开启 JavaScript 后刷新页面</noscript>` 说明无 JS 环境不可能通过。

这就是**下载器识别 0 个视频的直接原因**。

## 4. 为什么下载器拿不到（源码定位）

`video_grabber.py:576-604` 的 `fetch_html()`：

```python
cmd = [lp_path, "fetch", url, "--dump", "html",
       "--insecure-disable-tls-host-verification"]
...
if not html.strip() and re.match(r"^https?://", url, re.I):
    html = _curl_bytes(url, "", timeout).decode("utf-8", "replace")
```

- Lightpanda `fetch --dump html` 只做静态抓取，不执行页面 JS，不求解 PoW，也不保存/回传 Cookie；
- curl 兜底同样是无 JS 的裸 HTTP 请求；
- 两者拿到的都是 403 挑战页（非空！所以 curl 兜底不会触发额外重试判断），随后 `extract_videos()` 在挑战页里找不到任何 `.mp4/.m3u8` → 输出"发现 0 个视频"。

注意：`fetch_html()` 把 `err` 与 `html` 分开返回，403 状态码并未被当作抓取失败提示，日志里只会看到「源码 1608 字符」而非明确的反爬提示。

## 5. 解法验证（无需浏览器）

PoW 是确定性算法，完全可以在 Python 中离线求解，再带 Cookie 重取：

```python
import hashlib, re, subprocess

def solve_pow(challenge_html):
    c = re.search(r'var c="([0-9a-f]+)"', challenge_html).group(1)
    prefix = re.search(r'slice\(0,(\d+)\)==="(0+)"', challenge_html).group(2)
    n = 0
    while True:
        if hashlib.sha256(f"{c}:{n}".encode()).hexdigest().startswith(prefix):
            return n
        n += 1
# 本例 n=483，带 -b "hjv=483" 请求即返回 200 真实 HTML
```

实测带 `Cookie: hjv=483` 请求后得到 138,137 字节真实 HTML，DPlayer 配置里两条 m3u8：

```html
<div class="dplayer" data-config='{"video":{"url":"https:\/\/hls.wobiuy.cn\/videos5\/0ca8d6328274a6d236a29878df8edd96\/0ca8d6328274a6d236a29878df8edd96.m3u8?auth_key=1798166091-...&v=3&time=0","type":"hls"}, ...}'>
```

`extract_videos()` 已能正确处理 `data-config` JSON 与 `https:\/\/` 转义，直接返回 2 条完整直链。

## 6. 次级障碍与注意点

| 障碍 | 说明 |
|---|---|
| `auth_key` 时效签名 | `auth_key=1798166091-...` 为 Unix 时间戳签名，过期后需重新获取页面；不宜长期缓存视频直链 |
| AES-128 加密 | 清单含 `#EXT-X-KEY:METHOD=AES-128,URI=".../crypt.key?auth_key=..."`，v1.2.1 的 `_parse_key` / `_decrypt` 已支持 |
| 第二条清单空响应 | 实测第二次请求 `HTTP=200 SIZE=0`，可能受签名时效、单 IP 限流或需浏览器上下文影响；建议加"清单为空"的明确报错 |
| 挑战失败计数 | `sessionStorage` 的 `hjchn` 限制 30 秒 3 次；下载器每次请求独立无状态，不触发该计数，但频繁重取可能触发服务端 IP 级限流 |

## 7. 1.3.0 改造建议

在 `fetch_html()` 中加入通用 PoW 挑战自动通关（对普通站点零影响）：

1. 请求后检测响应是否为 PoW 挑战页：HTTP 403 或 `html` 含 `sha256(` 且含 `slice(0,` 与 `document.cookie`，提取 `var c="..."` 与难度前缀；
2. 在 Python 中有限次数穷举 `n`（上限 50,000,000，匹配 JS 逻辑），得到 `hjv=<n>`；
3. 使用带 Cookie 的请求重新抓取同一 URL（`urllib` 或 curl `-b`），必要时复用该 Cookie 请求后续 m3u8/key；
4. 若仍失败，在日志中明确输出「站点要求 JS PoW 验证，自动求解失败」并附挑战串，避免只报"发现 0 个视频"；
5. 下载 m3u8 时若返回空内容或 HTML（非 `#EXTM3U`），给出明确提示而非产出 0 字节文件。

## 8. 分支状态

- 本分支仅提交分析文档，不改动 `video_grabber.py`，不影响 `main` 上的 v1.2.1 发布版。
- 与 `analysis/missav-resolution`（TLS 阻断 + 分辨率分档）、`feature/ffdl-parser-1.3.0`（ffdl 载荷解析）相互独立，后续可一并纳入 1.3.0。

## 9. 复盘：为什么首版 1.3.0 测试版仍"无法识别"

对打包后的真实 EXE 做 GUI 自动化复现（填入网址 → 点击扫描 → 定时截屏 + 查询子进程命令行）得到关键证据：

| 观测 | 结果 |
|---|---|
| 扫描后 3s / 8s / 15s | `lightpanda.exe fetch ... --http-proxy http://127.0.0.1:3641` 仍在运行，未退出 |
| 扫描后 44s | 列表仍为「共 0 个视频」 |
| Lightpanda 超时上限 | `fetch_html()` 给 90 秒，且该站会输出数千字符 Vue warn 刷屏状态栏 |
| 同一 URL 用 curl 直接取 | 1.2s 返回 403 挑战页；本地求解 0.002s；带 Cookie 重取 ~1s 返回 138KB 真实 HTML |
| 同机 Windows 系统代理 | `ProxyEnable=0`，`ProxyServer=127.0.0.1:7890`（未启用）；`detect_proxy()` 只读环境变量，桌面双击时可能完全没有代理 |

**根因**：不是 PoW 求解算法失效，而是 `fetch_html()` 把 Lightpanda 放在最前面且给 90 秒超时。该站的 PoW 挑战 JS + Vue SSR 畸形 script 会让 Lightpanda 长时间挂起或崩溃，用户感知为"扫描无结果 / 识别 0 个视频"；即使最终超时后走到 curl，状态栏也已被 Vue warn 淹没，看不到 PoW 通关提示。

**修复（已打包进 1.3.0 测试版）**：

1. 抓取顺序改为 **curl 快速探测（15s）→ PoW 即时求解 → Lightpanda 仅作 JS 渲染兜底（30s）**；curl 已拿到含视频链接的完整页面时直接返回，完全不启动 Lightpanda。
2. `detect_proxy()` 增加读取 Windows 系统代理注册表（`ProxyEnable` + `ProxyServer`），覆盖桌面双击运行场景。
3. 屏蔽 Lightpanda 的 Vue warn 刷屏，状态栏只保留简短摘要与 PoW 通关/失败提示。

**验证**：确定性本地 PoW 服务器测试 0.167s 通关且不启动 Lightpanda；无代理环境变量下 `fetch_html()` 2.51s 返回 138,135 字节、2 条 m3u8；新打包 EXE 的真实 GUI 扫描 11s 内列出 2 个视频（第 1 条封面时长 10:30 已探测）。
