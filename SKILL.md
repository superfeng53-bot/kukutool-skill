---
name: kukutool-video-download
description: >-
  通过 dy.kukutool.com 纯 HTTP 解析短视频分享链接并本地下载原视频/音频（微信视频号、抖音、快手、小红书等）。
  小红书限流或 CDN 403 时改用 yt-dlp（可带 Chrome Cookie）。在用户提到 kukutool、酷酷工具、去水印解析、
  视频号/小红书下载、xhslink.cn、提取音频，或给出 weixin.qq.com/sph、v.douyin.com、xhslink 等分享链接时使用。
---

# KuKuTool 视频/音频下载

用纯请求调用 [dy.kukutool.com](https://dy.kukutool.com/) 的解析接口，拿到直链后下载到本地。站点自带的「提取音频」是浏览器端 ffmpeg.wasm；本技能下载视频后用本机 `ffmpeg` 抽音轨。

**用途边界**：仅用于用户有权保存的内容（如自己的素材、已获授权）。不要批量爬取、绕过付费墙或二次分发他人作品。

## Failure patterns（本技能要避免）

| 失败 | 原因 | 正确做法 |
|------|------|----------|
| 小红书直链 `curl` 403 | 下载带了 `Referer: dy.kukutool.com/`，`xhscdn.com` 拒收 | 脚本已按 CDN 选 Referer（XHS → `xiaohongshu.com`）；旧脚本需更新 |
| 批量 auth HTTP 429 / `securityDialog` | kukutool IP 限流（常见 `restrictionMinutes:20`，`auto_script`） | **立刻停轮询**；已写的 `.json` 可直接下 CDN；小红书改走 **yt-dlp** |
| 把「空鼓👆🏻」当视频下 | 分类标记无 URL | 只提取真实链接（`xhslink.cn` / `http(s)://…`） |
| 解析/CDN 下载卡住、超时、403，域名解析到 `198.18.x.x` | Clash/GGDD 开 TUN + DNS 劫持，国内域名被 fake-ip 送进（可能已失效的）代理节点 | 加 `--direct`：忽略系统代理 + 阿里 DoH 解析真实 IP，全程走本地流量（见下） |
| `parse 失败 HTTP 538` / `ORDINARY_REWARD_REQUIRED`「今日配费次数已用完」 | kukutool 免费额度当日耗尽（`adUnlockHours:6` 需看广告或升级会员），**与代理无关**，`--direct` 也救不了 | **立刻停手**，不要换 uwx_id 重试（等于绕过付费墙）；告知用户：等额度重置 / 自行看广告或升级 / 改 yt-dlp |
| `--direct` 或代理模式偶发 `curl: (35) SSL_ERROR_SYSCALL` | TUN/代理层握手被重置，非必现（实测约 1/3） | 脚本已内置**连接层自动重试 8 次**，无需手工重跑；全部重试失败才报错并给排查建议 |
| yt-dlp `could not find chrome cookies database`，但 `Cookies` 文件明明存在、`ls` 该目录报 `Operation not permitted` | macOS TCC 隐私保护：宿主 App 无「完全磁盘访问」，`listdir` 被系统拒绝（`dangerouslyDisableSandbox` 无效） | 让用户在 系统设置 → 隐私与安全性 → 完全磁盘访问 里给 WorkBuddy（或所用终端）打勾，重启后再用 `--cookies-from-browser chrome` |

**Verified by（2026-07-30）**：23 条 `xhslink.cn` → 项目 `65旧改六成超预算`；前 10 条 kukutool 解析后改 Referer 补下；后 13 条 kukutool 429 后用 `yt-dlp --cookies-from-browser chrome` 全成功。  
**Verified by（2026-07-31）**：素材库入库 `极端天气`×7 + `老年人`×4，全部 `xhslink.cn` 在完整权限下 `yt-dlp --cookies-from-browser chrome` 串行成功；无 URL 的分类空行跳过。下游裁切/去重见项目 skill `video-asset-library-ingest`。

**What didn't work**：对 kukutool 429 继续连打；用 kukutool Referer 下 `sns-video-*.xhscdn.com`；纯 curl 展开 `xhslink.cn`（常 404，需 yt-dlp/解析器跟跳转）；沙箱内 yt-dlp 读 Cookie/出网 → 小红书 403。

## 快速开始

```bash
# 依赖：curl、python3、cryptography；抽音频还需 ffmpeg；小红书兜底还需 yt-dlp
pip3 install cryptography
# 可选：pip3 install -U yt-dlp

# 解析 + 下载视频 + 抽音频
python3 ~/.agents/skills/kukutool-视频下载/scripts/download.py \
  "https://weixin.qq.com/sph/AyE8mZTEyN" \
  --out ~/Downloads/kukutool --audio

# 只看解析 JSON
python3 ~/.agents/skills/kukutool-视频下载/scripts/download.py "链接" --json-only

# 只要音频（下载后删除视频）
python3 ~/.agents/skills/kukutool-视频下载/scripts/download.py "链接" --audio-only
```

默认输出目录：`~/Downloads/kukutool/`，会写出 `{标题}.mp4`、可选 `{标题}.m4a`、以及 `{标题}.json` 元数据。  
**画质（硬）：** 解析 JSON 里 `videos[].video_fullinfo` 可能有「正常 / 超高清」等档；脚本默认下 **超高清（或 size 最大）**，禁止再用顶层 `url` / `videos[0].url` 的「正常」档。入库一律走这一档（小红书批量限流时改 yt-dlp `-f "bv*+ba/b"`，同源最高）。

## Agent 工作流

1. 从用户消息提取分享链接（可含前后文案，脚本会用正则取出 URL）。**跳过无 URL 的分类行**。
2. 执行 `scripts/download.py`；用户要音频时加 `--audio` 或 `--audio-only`。**本机装有 GGDD/Clash，默认加 `--direct`**；若沙箱/环境变量代理导致 `--direct` 也连不上（SSL_ERROR_SYSCALL），改用 `--proxy http://127.0.0.1:9674`（见下方「本机 fake-ip 坑」）。
3. **批量**：串行 + 每条间隔 ≥2s；条数多（≥8）时优先按「小红书 → yt-dlp」或极慢节奏，避免触发 kukutool IP 冷却。
4. 失败分流：
   - **下载 403 且已有同名 `.json`**：用 JSON 里 `video_fullinfo` 超高清（或 size 最大）URL，以平台匹配的 Referer 再 `curl`（不必重新 parse）。
   - **auth/parse 429 / `securityDialog`**：停止 kukutool；小红书走下方 yt-dlp；其他平台告知冷却分钟数后重试。
   - 其它：把 stderr 原文给用户，并按 [reference.md](reference.md) 排查。
5. **不要**用浏览器自动化当主路径；只有纯请求与 yt-dlp 都失败且用户明确要求时再考虑打开网页。

### 本机 fake-ip 坑（GGDD / Clash）—— 用 `--direct`

**现象**：解析卡住、CDN 下载超时/403、或 `dig +short dy.kukutool.com` 返回 `198.18.x.x`。
**根因**：本机装了 GGDD.app（mihomo/Clash Meta 内核，系统代理 `127.0.0.1:9674`），TUN + DNS 劫持把国内域名解析成 fake-ip `198.18.x.x` 并送进代理节点；节点失效或被服务端拒绝时，纯 HTTP 解析和 CDN 下载全挂。实测（2026-12-14）：`dy.kukutool.com` 被劫持到 `198.18.5.115`，`v6-kefu.douyinvod.com` 到 `198.18.6.80`。
**解决**：所有下载命令加 `--direct`：

```bash
python3 ~/.agents/skills/kukutool-视频下载/scripts/download.py "链接" --out <目录> --direct
```

`--direct` 内部：`curl --noproxy '*'`（忽略系统代理）+ `--resolve dns.alidns.com:443:223.5.5.5 --doh-url https://dns.alidns.com/dns-query`（阿里 DoH 查真实 IP），全程本地流量，证书校验保持开启（`ssl_verify=0`）。实测 `dy.kukutool.com → 222.167.33.54` 真实 IP，抖音链接完整下到 1080p。
**兼容**：不加 `--direct` 时行为与旧版完全一致；WorkBuddy 沙箱环境本身走国内出口，加不加都能下。

**2026-12-18 实测补充（WorkBuddy 沙箱）**：沙箱自带的 `HTTP(S)_PROXY=http://127.0.0.1:60810` 访问 `dy.kukutool.com` 同样报 `SSL_ERROR_SYSCALL`，此时 `--direct`（阿里 DoH 直连）也连不上；但本机 Clash 代理 `http://127.0.0.1:9674` 通（HTTP 200）。**此时改用 `--proxy`**：

```bash
python3 ~/.agents/skills/kukutool-视频下载/scripts/download.py "链接" --out <目录> --proxy http://127.0.0.1:9674
```

- `--proxy <url>`（或环境变量 `KUKU_PROXY`）：给 curl 传 `-x`，显式覆盖环境变量里的代理（如沙箱的 60810）；与 `--direct` 互斥，二选一。
- 脚本的 `curl()` 与 `curl_download()` 均已内置连接层自动重试（`CONN_RETRIES = 8`，退避 0.8s→2s）：偶发 TLS 重置自动恢复，不用再手工重跑或套 wrapper；全部失败时抛错并提示「① --proxy … ② --direct … ③ 检查 HTTP(S)_PROXY」。

6. **替换旧房换新 BGM**（若用户要求）：
   - `ffmpeg` 把 `.m4a` 转成短文件名 `bgm/<短名>.mp3`
   - 删除旧曲及对应 `.beat-cache.json`
   - 再 `node remotion-compare/scripts/render_job.mjs --id NNN --prefer-bgm <短名>.mp3 --json`
   - 成片时长会自动对齐新 BGM 全长

## 小红书兜底：yt-dlp

kukutool 限流或 XHS 直链异常时：

```bash
pip3 install -U yt-dlp
yt-dlp --cookies-from-browser chrome \
  -f "bv*+ba/b" --merge-output-format mp4 \
  -o "/path/to/out/%(title).80s [%(id)s].%(ext)s" \
  --no-playlist --no-overwrites \
  "http://xhslink.cn/o/xxxx"
```

- Chrome Cookie 读取可能触发钥匙串授权；无 Cookie 有时也能解析，失败再加 `--cookies-from-browser chrome`。
- **抖音**必须带 cookies：纯请求会 `HTTP 403 → Fresh cookies are needed`，`iesdouyin.com` 分享页 SSR 的 `_ROUTER_DATA` 已不再含 `play_addr`（`iteminfo` / `reflow` 接口也失效）。所以抖音只能靠 yt-dlp + 浏览器 cookies。
- 走代理时加 `--proxy ""` 强制本地流量，配合上面的 TCC 授权使用。
- 标题偶发为 `XiaoHongShu video #<id>`：按用户文案/笔记标题重命名。
- 开源备选（需自行配 Cookie/环境）：[JoeanAmier/XHS-Downloader](https://github.com/JoeanAmier/XHS-Downloader)。

## 协议摘要（实现已封装在脚本）

1. `GET /` 拿 Cookie  
2. `POST /api/{authRoute}`，body：`{requestURL, pagePath:"/", mode:"single"}` → `authKey` + `authSeed`  
3. 明文参数 AES-GCM 加密后 `POST /api/parse`（字段名随前端 profile 混淆）  
4. 若 `encrypt:true`，按站点 `kukudemethod` 解密得到 `title/url/videos/pics`  
5. `curl` 下载 `url`（**按 CDN 选 Referer**）；音频用本机 `ffmpeg -vn`

完整字段、加解密步骤、限流/验证码说明见 [reference.md](reference.md)。

## 常见失败

| 现象 | 处理 |
|------|------|
| auth/parse 非 200 或 `securityDialog` | IP/频率限制；**停**；读 `restrictionMinutes`；XHS 改 yt-dlp |
| `parse 失败 HTTP 538`（`ORDINARY_REWARD_REQUIRED`） | 当日免费额度用完；非网络问题，隔天重置或用户自行解锁 |
| `status` ≠ 0 | 链接失效/平台暂不支持；核对链接是否完整 |
| 下载 403（尤其 `xhscdn.com`） | 先查 Referer 是否误用 kukutool；有 `.json` 则换 Referer 重下；否则重新 parse 或 yt-dlp |
| 无 `ffmpeg` | `brew install ffmpeg`，或只下视频 |
| yt-dlp 读 Chrome Cookie 卡住 | 在系统钥匙串放行，或改用 safari / 导出 cookies.txt |

## 验证过的例子

- 输入：`https://weixin.qq.com/sph/AyE8mZTEyN`
- 结果：约 14.6s H264+AAC；`--audio-only` → `.m4a`
- 已用于旧房换新：转成 `bgm/没有天赋那就一直重复.mp3`，成片对齐约 14.67s
- 小红书批量：`xhslink.cn/o/...` ×23 → kukutool+Referer 补下 / yt-dlp 兜底（2026-07-30）
