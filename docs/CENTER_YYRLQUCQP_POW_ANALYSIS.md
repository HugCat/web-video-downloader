# center.yyrlqucqp.cc 三网址识别失败分析与修复

分支：`analysis/center-pow-redirect`（基于 `feature/mrds-diag-1.3.3`）
分析日期：2026-12-31

## 一、结论速览

| 网址 | 当前状态（修复前） | 真实原因 | 修复后结果 | 是否程序缺陷 |
|---|---|---|---|---|
| `https://center.yyrlqucqp.cc/archives/201040/` | 识别 0 个 | 301 域名轮换 + `hjv` PoW 挑战 + 跨域 Cookie 丢失 | 拿到 200 页面，解出 1 条 HLS m3u8（AES-128，软件已支持） | 是（已修复） |
| `https://center.yyrlqucqp.cc/archives/200994/` | 识别 0 个 | 同上 | 拿到 200 页面，解出 1 条 HLS m3u8 | 是（已修复） |
| `https://center.yyrlqucqp.cc/archives/201007/` | 识别 0 个 | 同上；**且页面本身为付费/登录解锁视频** | 拿到 200 页面，`video.url` 为空，界面输出「需登录/付费解锁，源码中无播放地址」 | 抓取缺陷已修复；无直链属站点业务限制 |

## 二、根因链（四层叠加）

1. **CloudFront 前置 + 域名轮换**
   - DNS：`center.yyrlqucqp.cc` → CNAME `d166n4jmy08s89.cloudfront.net`（多 IP 负载均衡，Pop=`HKG61-P1`）。
   - 源域返回 `301 Moved Permanently`，`Location` 在 `center.eqfqbksog.cc` / `pqguz.eqfqbksog.cc` 之间轮换；响应头含 `x-haijiao-role: web`、`x-node: hj07`，属「海角」站群。
2. **403 JS PoW 挑战页**
   - 新域首次请求返回 `403 Forbidden` + 约 1.6 KB 挑战页：
     ```js
     var c="b27fab9cd7a5fad722a16803";
     for(;n<50000000;n++){ if(sha256(c+":"+n).slice(0,3)==="000") break; }
     document.cookie="hjv="+n+"; path=/; max-age=86400; SameSite=Lax; Secure";
     location.reload();
     ```
   - 本地穷举 `n=18849` 约 **0.03 秒**，v1.3.0 的 `_pow_challenge_info` / `_pow_solve` 本可秒解。
3. **v1.3.3 的关键 Bug：Cookie 记错域 + curl -L 跨域剥离 Cookie**
   - 旧 `fetch_html` 先用 `_curl_probe_ex`（带 `-sSL`）直接跟随 301，拿到的挑战页来自**跳转后的新域**，却把 `POW_COOKIES` 记在**原始 URL 的 host**（`center.yyrlqucqp.cc`）。
   - 随后 `_curl_bytes(url, ...)` 从原始 URL 重取，`curl -L` 跨域重定向时按安全策略**剥离手工设置的 `Cookie` 头**，到达新域时仍是 403；且 `_curl_bytes` 带 `-f`，直接抛出 `curl: (22) The requested URL returned error: 403`。
   - 结果 PoW 解出但永远无法通关，最终返回挑战页文本 → 识别 0 个视频。
4. **CloudFront 偶发 0 字节挂起（curl 28）**
   - 同一 URL 部分连接 TLS 握手成功（ALPN http/1.1）、GET 发出后 0 字节超时；换一次 TCP 连接（DNS 轮换 IP）即恢复。旧逻辑未重试，直接落入 Lightpanda 30 秒无效兜底。

## 三、修复内容

| 位置 | 修改 |
|---|---|
| `browser_headers(..., page_mode=False)` | 新增页面导航头模式（`Accept: text/html...`、`Sec-Fetch-Dest: document`、`Sec-Fetch-Mode: navigate`、`Upgrade-Insecure-Requests: 1`），与资源请求头分离 |
| `_parse_http_step` / `_header_get` / `_curl_step` | 新增 curl 单步请求（不加 `-L`、带 `--compressed`、支持自定义代理与 `--noproxy`），解析状态码/响应头/body，跳过 `CONNECT 200` 隧道行 |
| `_fetch_with_pow` | 闭环处理「单步请求 → 手动跟随 301 → 当前域求解 PoW → 带 Cookie 重试当前域」；跨域跳转清空旧 Cookie 与重试计数；curl 28 超时自动换连接重试 2 次并做直连对照；TLS 阻断直接给出精准诊断 |
| `fetch_html` | 优先走 `_fetch_with_pow`，成功后记录 `LAST_FETCH_INFO[url]`；明确 PoW/出口阻断类错误不再空等 Lightpanda |
| GUI 扫描流程 | `source_ref` 更新为 301 后的最终地址（用于 m3u8 Referer 与「复制来源网页链接」）；页面含 `付费视频解锁` / `paidInfoError` 且无视频时输出明确提示 |

## 四、验证结果

| 测试 | 结果 |
|---|---|
| 三网址真实网络回归 `test_center_pow_redirect.py` | **9 PASS / 0 FAIL**；201040、200994 各解出 1 条 `hls.wobiuy.cn/...m3u8?auth_key=...`；201007 输出付费解锁提示 |
| PoW 挑战页独立单测 | `('hjv', 'b27fab9cd7a5fad722a16803', '000')` → `('hjv', '18849')` |
| m3u8 清单可拉取性 | `#EXTM3U` 14,815 字节，`#EXT-X-KEY:METHOD=AES-128`（软件已支持解密合并） |
| 历史回归（v1.3.0 / 1.3.1 / 1.3.2 / 1.3.3 / 右键 / 目录 / PoW 优先） | **145 PASS / 0 FAIL** |

## 五、使用建议

- 201040、200994 升级本分支代码后可直接识别并下载（m3u8 带时效 `auth_key`，建议识别后尽快下载）。
- 201007 在页面源码中 `"video":{"url":""}` 且存在「付费视频解锁」标记，未登录/未付费时任何下载器都无法取得直链；如需该片需自行在浏览器登录并获取对应权限。
- 若后续再次出现识别 0 个，先用「重新识别失败网址」按钮；若状态栏提示出口阻断，则换可用代理或在浏览器另存为 HTML 粘贴到②源码框。
