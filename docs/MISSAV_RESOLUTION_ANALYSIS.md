# missav.ai 分辨率分档视频地址可获取性分析

- 分支：`analysis/missav-resolution`（基于 `main` / `7dc5d37`）
- 目标网址：`https://missav.ai/cn/mird-286-uncensored-leak`
- 分析日期：2026-12-24
- 项目基线：网页识别下载器 v1.2.1

## 1. 结论摘要

| 问题 | 结论 |
|---|---|
| 当前环境能否直接打开该页面？ | **不能**，链路层 TLS 握手被阻断（见 §2）；但用户提供的源码已成功解出真实地址（见 §8） |
| 能否在源码上区分出视频文件的分辨率？ | **能**。源码里的 eval-Packer 混淆块解出 3 条 m3u8，路径直接标注 `720p`、`1080p`，另有 `playlist.m3u8` 主清单（见 §8） |
| 现有 v1.2.1 下载器能解出这些地址吗？ | **能解出 3 条**（实测 `unpack_js_packers` + `extract_videos`），但**不会标注分辨率**，会列成「标题 [1][2][3]」 |
| 是否需要改下载器？ | 需要，见 §5「1.3.0 改造清单」；核心是分辨率标签识别、同源多档去重与默认选最高档 |
| 解出的直链能否直接下载？ | CDN `c.surrit.com` 可达，但返回 Cloudflare「Attention Required!」挑战页，需浏览器 Cookie/挑战通过（见 §8） |

## 2. 实测网络诊断（本次现场结果）

对 `https://missav.ai/cn/mird-286-uncensored-leak` 逐项实测：

| 工具 | 结果 |
|---|---|
| `curl -L`（走系统代理 `127.0.0.1:13806`） | `CONNECT missav.ai:443` 返回 `200 Connection Established`，随后 `schannel: failed to receive handshake, SSL/TLS connection failed`（curl 35） |
| `curl -k --http1.1`（忽略证书） | 同样 curl 35，TLS 握手失败 |
| `curl --noproxy '*'`（直连） | `Recv failure: Connection was reset`（curl 35） |
| Lightpanda `fetch --dump html --insecure-disable-tls-host-verification --http-proxy` | 退出码 1，`page failed ... err=SslConnectError`，输出仅 132 字节错误日志 |
| Python `ssl` 经代理 CONNECT | CONNECT 200 成功，`SSLEOFError: UNEXPECTED_EOF_WHILE_READING`（TLS 握手阶段对端直接断开） |
| 对照：`https://example.com/` 经同一代理 | HTTP 200 / 577 字节，证明代理本身正常 |

**诊断**：代理到 `missav.ai` 的 TLS 隧道在握手阶段被上游主动关闭（SNI/域名级阻断），换 UA、忽略证书、改 HTTP/1.1 均无效。因此**无法由程序直接打开页面**，但改由用户导出源码后已在源码中解出真实地址与分辨率档位（见 §8）。

> 注：不要在此环境尝试绕过网络封锁。只需在能正常访问该站点的网络下按 §6 提供材料，即可完成真实地址验证。

## 3. 「区分分辨率」的视频地址通常如何组织

区分清晰度的站点一般使用以下三种之一，前两种最常见：

1. **HLS 多码率主清单（master.m3u8）**
   页面里只有一个主播放列表地址，内容形如：
   ```m3u8
   #EXTM3U
   #EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=640x360,CODECS="avc1.64001f"
   https://cdn.example.com/v/xxx/360p/index.m3u8
   #EXT-X-STREAM-INF:BANDWIDTH=3500000,RESOLUTION=1280x720
   https://cdn.example.com/v/xxx/720p/index.m3u8
   #EXT-X-STREAM-INF:BANDWIDTH=6500000,RESOLUTION=1920x1080
   https://cdn.example.com/v/xxx/1080p/index.m3u8
   ```
   清晰度不是三个独立链接，而是同一个主清单下的子流；浏览器切清晰度时才请求对应子清单。

2. **播放器配置里并列多个分辨率地址**
   页面 `<script>` / `<video>` / JSON 里直接给出 `sources: [{label:"360p", url:"...m3u8"}, ...]`，或按 `?res=1080` / `?quality=720` 参数拼接。此类经常被 eval-Packer / Base64 / 混淆字符串包裹。

3. **前端 API 动态换取签名地址**
   页面只写视频 ID，点播放时由 JS 请求某个 JSON 接口拿到带时效 token 的 m3u8 地址；静态 HTML 里看不到完整直链。

**可获取性判断**：
- 三种方式都能拿到下载地址，但需要的能力不同：① 需要下载器会展开 master.m3u8；② 现有 `extract_videos` + `unpack_js_packers` 已能覆盖明文与 Packer 混淆；③ 需要浏览器渲染/网络请求拦截或还原接口签名。
- **分辨率分档本身不增加破解难度**，反而是好事：只要拿到主清单或任一档 m3u8，就能通过 `#EXT-X-STREAM-INF` 知道所有档位并选择最高画质。

## 4. 现有 v1.2.1 的能力边界（源码定位）

| 环节 | 当前行为 | 位置 |
|---|---|---|
| HTML 视频提取 | `extract_videos()` 收集 `.mp4/.m3u8` 等直链，去重，排除 h265/hevc 备用流；静态展开 eval-Packer 混淆 | `video_grabber.py:465-545` |
| 主清单展开 | **无**。`download_m3u8()` 直接把输入框里的 URL 当媒体清单处理，遇到 `#EXT-X-STREAM-INF` 不会选择子流 | `video_grabber.py:773-815` |
| 多分辨率条目 | `_scan_worker()` 对每个 URL 建一个条目；`vt = title if len(vids) == 1 else f"{title} [{vi}]"` —— 无清晰度标签，仅序号 | `video_grabber.py:1752-1768` |
| 封面/时长探测 | 每个分辨率都会单独跑一次 `probe_video()`，重复请求、列表冗长 | `video_grabber.py:1763-1767` |
| 下载命名 | 由 `safe_filename_from_title()` 取网页标题，多个档位会生成多个几乎同名的文件 | `video_grabber.py:1005-1017` |

**实测后果**：若一个页面同时给出 360p/720p/1080p 三个 m3u8，v1.2.1 会列出「标题 [1] / 标题 [2] / 标题 [3]」，用户无法分辨哪条是 1080p，且可能误下载低清档。

## 5. 1.3.0 改造清单（建议实现）

1. **master.m3u8 解析与展开**（核心）
   - 识别清单中的 `#EXT-X-STREAM-INF:BANDWIDTH=...,RESOLUTION=WxH,...` 及紧随其后的子清单地址（相对路径按主清单 URL `urljoin`）。
   - 解析出 `width x height`、`bandwidth`、`codecs`，生成结构化档位列表。
   - 同名同视频的多条子流去重，按 `height` 降序，默认只保留最高档（或按用户设置保留全部档位）。

2. **清晰度标签与界面展示**
   - 在条目标题追加 `· 1080p` 等标签，而不是 `[1][2][3]`；列表新增「清晰度」列，或复用 `fmt` 字段显示 `HLS·1080p`。
   - `probe_video()` / 封面探测只对最终选中的档位执行，避免三倍请求。

3. **混淆/动态地址兼容**
   - 复用已有的 `unpack_js_packers()` 静态解码层；对 JS 里形如 `res: "1080p" ... url: "...m3u8"` 的键值对做标签关联。
   - 对同一 `job_id` / 同一路径前缀、仅分辨率段不同的多个 m3u8 做同源合并，归为一个视频的多档位。

4. **下载兜底**
   - `download_m3u8()` 碰到主清单时自动选最高 `RESOLUTION` 子流（或用户指定档位），避免把主清单当媒体清单下载出 0 字节/损坏 MP4。
   - 保留 AES-128 密钥与 `#EXT-X-MAP` init segment 处理（v1.2.1 已具备）。

## 6. 需要用户补充的材料（用于真实地址验证）

用户已提供网页源码并解出 3 条分档地址（见 §7）。若下一步要验证实际媒体分片与通过 Cloudflare 挑战，可再提供：

1. 在能打开该页面的浏览器里「另存为 HTML」，把源码粘贴到下载器「② 粘贴网页源码」框，或保存到本地后把文件路径发来；
2. 浏览器 F12 → Network，筛选 `m3u8` / `mp4`，复制请求地址（尤其是含 `master` / `index` / `playlist` 的主清单 URL）；
3. 提供该站点可用的网络/代理配置（仅用于测试，不必写入发布版）。

拿到任意一份后，即可用 §5 的解析逻辑验证「能解出几档、最高几 p、直链是否带签名时效」，并据此把功能合并进 1.3.0。

## 7. 实测：从用户提供的源码中区分分辨率

用户提供文件：`D:\Documents\Desktop\新建文本文档 (4).txt`（253,268 字节，4304 行）。

### 8.1 文件构成

- 开头 862 字符是 `ffdl:` Base64 片段，长度 857（mod 4 = 1）**被截断**，无法解码；与网页源码无关，应是复制时混入的前一份密文残段。
- `<!DOCTYPE html>` 起为真实网页源码，页面标题为 `SONE-914 ...`（注意与最初给出的 `mird-286-uncensored-leak` 不是同一条目，说明实际导出的是另一个视频页）。

### 8.2 eval-Packer 解码结果（分辨率明确）

源码位置 217933 处有一个 Dean Edwards eval-Packer 块（base=17, 17 项字典），还原后得到：

```js
source='https://c.surrit.com/880e5326-3da1-4e69-9bb6-8693ecdb3237/playlist.m3u8';
source842='https://c.surrit.com/880e5326-3da1-4e69-9bb6-8693ecdb3237/720p/video.m3u8';
source1280='https://c.surrit.com/880e5326-3da1-4e69-9bb6-8693ecdb3237/1080p/video.m3u8';
```

即**三条 URL 已在源码中按分辨率区分**：
| 变量 | 地址 | 含义 |
|---|---|---|
| `playlist.m3u8` | `.../playlist.m3u8` | HLS 主清单，内含 `#EXT-X-STREAM-INF` 各档位 |
| `source842` | `.../720p/video.m3u8` | 720p 独立流（不支持 HLS 时兜底） |
| `source1280` | `.../1080p/video.m3u8` | 1080p 独立流（iPad/触屏设备使用） |

播放器逻辑进一步印证：桌面端用 `Hls.js` 加载 `source`（主清单），Plyr 的「画质」菜单由 `window.hls.levels.map(level => level.height)` 生成，即完整档位表写在主清单的 `RESOLUTION` 属性里。

### 8.3 现有 v1.2.1 实测

用 v1.2.1 中的 `unpack_js_packers()` + `extract_videos()` 直接跑这份源码：
- 静态解码展开 5 层，第 0 层即还原上述 3 条 m3u8；
- `extract_videos()` 返回 **3 条**地址（全部正确）。

**缺口**：3 条属于同一视频的不同档位，v1.2.1 会生成「标题 [1] / 标题 [2] / 标题 [3]」，不显示 `720p`/`1080p`，并对 3 条各探测一次封面与时长。这正是 1.3.0 要补的分辨率标签与同源去重。

### 8.4 直链可达性

对 `c.surrit.com` 三条地址发起请求：TLS 连通（与 `missav.ai` 不同），但返回 Cloudflare「Attention Required!」挑战页（403 HTML），说明流 CDN 有 CF 防护，需要在浏览器上下文通过挑战并携带 Cookie，或由浏览器导出带签名的实际请求。

### 8.5 1.3.0 针对性改造

1. **路径分辨率识别**：从 URL 路径段匹配 `(?:^|/)(360|480|720|1080|2160)p(?:/|_|\.|$)`，给条目打上 `720p` / `1080p` 标签（本例两条独立流可直接命中）。
2. **同源多档合并**：按 UUID/公共路径前缀把 `playlist.m3u8`、`720p/video.m3u8`、`1080p/video.m3u8` 归为同一视频；默认保留最高档（1080p），主清单作为可选档位。
3. **主清单展开**：请求 `playlist.m3u8`，解析 `#EXT-X-STREAM-INF:...RESOLUTION=WxH` 补全未写在 URL 里的档位。
4. **CF 防护提示**：`download_m3u8()` 检测到返回 HTML 而非 `#EXTM3U` 时，明确提示「CDN 返回 Cloudflare 挑战，需浏览器通过验证后重试」，避免把 403 页面当作媒体清单下载出损坏 MP4。

## 8. 分支状态

- 本分支只提交分析文档，不改动 `video_grabber.py`，不影响 `main` 上的 v1.2.1 发布版。
- 另一个分支 `feature/ffdl-parser-1.3.0` 已开始 `ffdl:` 载荷解析管线，两者可在后续合并到 1.3.0 时一并纳入（本分支不依赖它）。

