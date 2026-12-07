---
name: media-download
description: Use when the user wants a song, album, video, or audio track downloaded as a file — 点歌、下载歌曲、下载专辑、要 mp3、要无损 FLAC、按歌名搜歌、批量下载歌单、下载 B 站视频、下载 B 站音频、bilibili.com/video/BV...、b23.tv 短链、下载 YouTube 视频或音频、youtube.com/watch?v=...、下载 MV、下载现场版/翻唱/中文二创、网易云/QQ音乐/B站/YouTube 音源选择。Probes multiple sources in priority order, checks the network path first, and verifies every file on disk before reporting success. Works on Windows, macOS, and Linux.
---

# 媒体下载（多源路由 · 跨平台）

## 使用边界（先读这段）

> **仅供个人学习、技术研究与已获授权内容的下载使用；不用于商业用途。**
>
> - 本 skill **不含任何 DRM 规避 / 解密代码**，不含密钥生成工具，不含任何第三方平台凭据；
>   调用的都是各平台公开、免登录的接口。
> - **音乐著作权归各自权利人所有**；本 skill 不托管、不存储任何音乐文件。
> - 使用者须自行确保符合适用法律法规与各平台服务条款，**作者不承担任何法律责任**。
> - **遇到平台明确限定版权的曲目时（如 VIP / 付费），如实报告并停止该曲，不要绕过平台的内容授权判定。**
>   换源只适用于**同一曲目在不同平台都有合法提供**的情况（例如某平台提供免费完整版、
>   另一平台只有付费版）——**换的是平台，不是绕过付费墙**。
> - 请通过官方渠道支持艺人。
>
> 完整声明见 [README.md](README.md)。

---

> 合并了原 `music-download` / `bilibili-automated-download` / `youtube-automated-download` 三个 skill。
> 现在是**一个 skill，一条统一流程**，脚本全部是 Python 3（Windows / macOS / Linux 通用）。

> **本文所有命令示例都写成占位形式**：`<py>` = 解释器命令词（阶段 0 的 `ENV|pycmd`），
> `<skill>` = skill 根目录绝对路径（`ENV|skilldir`），`<outdir>` = 输出目录（`ENV|outdir`）。
> **执行前先用阶段 0 的结果替换掉这三处**，不要照抄 `python3` 或相对路径——
> Windows 上没有 `python3`，别的 agent 的工作目录也不是本仓库。

## 阶段 0 — 环境识别（每次会话最先跑）

**先认识这台运行环境，再碰音源。**

这个 skill 会被装进**很多种 agent 运行时**（Claude Code / Cursor / Codex / MCode / Gemini CLI 等）
跑在**很多种操作系统**上（Linux / macOS / Windows，含 WSL 与 Git Bash）。
所以**任何路径、解释器名、shell 语法都不要写死**——用下面的脚本把它们测出来，再照着执行。

跳过这一步的代价：错误会以「音源问题」的样子出现，把你引到错误的排查路径上：

- 没有 ffmpeg → netease.py --flac 在转码步炸掉，却报成「下载失败」
- 输出目录只读 / 配额耗尽 → 下载成功，最后 os.replace 抛 ENOSPC，整首歌丢失
- 解析器活着但媒体 CDN 被墙 → probe.py 照样打印 br=320，下载卡在 0 字节
- yt-dlp 没装 → YouTube 路线的失败原因被误读成「风控」
- Windows 上没有 python3 → 第一条命令就 command not found，agent 转而手搓 curl

```
<py> <skill>/scripts/env_check.py

# Windows 上若 python3 不存在，改用 python 或 py -3
# env_check.py --json 输出等价 JSON
```

输出（每行一个事实，可机器解析）：

```
ENV|agent|<runtime-name>|<evidence>
ENV|os|<platform> <release> <machine>
ENV|shell|<bash|powershell|cmd|sh>|<evidence>
ENV|py|<version> <executable>
ENV|pycmd|<python3|python>|<evidence>
ENV|tool|<name>|<version|missing>
ENV|skilldir|<abs path of the skill root>
ENV|outdir|<path>|<writable|not-writable>|<freeMB>
ENV|net|<source>|<ok|blocked|unknown>|<detail>
PLAN|<platform>|<ready-to-paste command>|<reason>
SUMMARY|ok=N|warn=N|fail=N
```

**读法**

| 行 | 怎么用 |
|---|---|
| ENV|agent | 当前是哪种 agent 运行时，用于选择下面的执行规范 |
| ENV|shell | 命令该用 POSIX 还是 PowerShell 语法 |
| ENV|pycmd | **解释器命令词**，直接拿它拼命令，别自己猜 python3 / python / py |
| ENV|skilldir | **skill 根目录绝对路径**；所有脚本路径都从它拼，别写死 /workspace |
| ENV|outdir | 输出目录 + 是否可写 + 剩余空间；可写且余量足才继续 |
| ENV|net|<源> | 该源此刻可达吗；blocked 就**直接换源，不要重试** |
| PLAN|<平台> | **可直接粘贴的完整命令**，含解释器、脚本绝对路径、参数 |


### 幂等：什么时候可以跳过阶段 0

阶段 0 的产出（agent / shell / pycmd / skilldir / outdir / 各源可达性）在**一次会话内不会变**。
已经跑过就复用，不要重复消耗 10–15 秒。

| 情况 | 动作 |
|---|---|
| 本会话已跑过 env_check | **跳过**，直接用上次的 `ENV|pycmd` / `ENV|skilldir` / `ENV|outdir` |
| 只是切换了输出目录 | 只重跑 `env_check.py --outdir <新目录>`（不用全量重探网络） |
| 某个源刚失败、怀疑网络变了 | 只跑 `netcheck.py --only <组>`（0.6s），不用全量 env_check |
| 换了机器 / 换了 agent 运行时 | 必须重跑 |

**同理适用于探测（阶段 1）**：同一批歌已经 probe 过且候选 id 已确认，
不要为了「稳妥」再 probe 一遍——probe 不是幂等探活，重复调用只会增加解析器压力
（实测：网易云解析器在高频请求下会整体 503）。

耗时约 10–15 秒。这是唯一一个**每次会话都值得先跑**的脚本；
netcheck.py 是按需深挖工具，不是它的替代品。

---

## 跨 agent / 跨 OS 执行规范

**核心规则：脚本路径一律从 ENV|skilldir 拼，解释器一律用 ENV|pycmd。**

| 环境 | 解释器 | 路径写法 | 引号 |
|---|---|---|---|
| Linux / macOS / WSL | python3 | POSIX 绝对路径 | 双引号包住含空格的路径 |
| Windows + PowerShell | python 或 py -3 | Windows 绝对路径 | 双引号；**PowerShell 里 & 是调用运算符**，路径带空格必须 & "C:\path\x.py" |
| Windows + cmd.exe | python | Windows 绝对路径 | 双引号 |
| Windows + Git Bash / MSYS | python | /c/Users/... 风格 | 双引号 |

**其它跨环境要点**

1. **不要写死 python3** —— Windows 默认只有 python；部分 Linux 也可能没有 python3 这个别名。
2. **不要写死 /workspace、/tmp、~** —— 输出目录优先用 resolve_download_dir() 的结果（浏览器下载目录 → OS 约定 → ~/Downloads），Windows 下是 %USERPROFILE%\Downloads。
3. **不要用 shell 专属语法** —— 管道/重定向/&& 链在 cmd.exe 和 PowerShell 里各不相同；要链命令就**拆成多次调用**，一次一条。
4. **不要用 heredoc 喂 Python** —— python - <<EOF 在 Windows 完全不可用。需要多行脚本时用 write 工具落盘成 .py 再执行。
5. **路径转义**：JSON/字符串里 Windows 路径要写成 C:\\Users\\...；shell 里用正斜杠 C:/Users/... 通常更省事（Windows Python 接受正斜杠）。
6. **agent 运行时差异**：Claude Code / Cursor / Codex 等允许直接执行 shell；某些运行时**没有 GUI 控制能力**，此时 GUI 路线（browser-use / computer-use）不可用，直接走接口或请用户手动下载。
7. **输出交付**：任何 agent 运行时的下载目录都可能与用户实际看到的目录不同；**必须显式传 --outdir**，并在回报里给出绝对路径。
## 核心原则

**先探测，再选源，最后下载。源选错，后面全白干。**

1. 同一首歌在不同平台是**不同的母带**。320k 的搬运不一定比 128k 的正版好——要先看是不是同一录音。
2. **报源的真实码率**，不报转码后的码率。128k 源转 320k 仍然是 128k 的音质。
3. **不擅自换源**：换平台、换上传者都要先量、再说清楚换成了什么。
4. **磁盘文件是唯一判据**：`ffprobe` 能读出流 + 声道 + 时长对得上。页面提示不算。
5. **网络路径先于音源选择**。YouTube 在部分网络下根本不可达，先探路再决定走哪条路。
6. **接口优先，GUI 是最后手段**。GUI 路线需要 computer-use MCP，多数环境没有——没有就直说。
7. **串行，不并发**。同一音源的请求一个一个来（manifest 顺序执行），不要并发压同一个解析器——实测并发会让它更快 503。
8. **用户没规定码率时，第一个匹配的对象就是答案**。候选要过三道核对（artist 对得上、时长与官方差 ≤2s、不是伴奏/翻唱/降调），**过完即下**——不要为了"挑更高码率"把多个候选都下载一遍比大小。用户明确要码率（"要 320k""要无损"）时才横向比较（见 `references/edge-cases.md` 第一节）。
9. **换源 ≠ 绕过付费墙**。某个平台对某曲设了版权限制（试听片段 / VIP 拒绝）时：**如实报告该曲在此源不可得**，然后看**别的平台是否有该曲的合法完整版**（例如某平台提供免费完整版）。**绝不为了拿到某首歌而规避平台的授权判定**——那属于规避技术措施，法律风险远高于工具本身。
10. **版本标记默认排除，用户点名则优先**。候选带 `DJ` `live` `翻唱` `伴奏` `remix` `混音` 等标记时默认排除（要原唱）；但**查询里点名了某个版本，该版本反而优先**——「九万字 DJ」要的是 DJ 版，不是原版。只豁免用户点名的那一个标记。

## 环境要求

| 依赖 | 必需性 | 说明 |
|---|---|---|
| **Python 3.8+** | 必需 | 所有脚本都是 Python；用 `python3` 或 `python` |
| **ffmpeg + ffprobe** | 转码必需 | 不装也能下原始 MP3/FLAC/MP4，但无法转码、无法校验时长 |
| **yt-dlp** | 仅 YouTube | `pip install yt-dlp`；pypi 被挡时用镜像，见下 |

**装不上 yt-dlp 时的镜像（国内网络实测）**：

```bash
pip install -i https://pypi.tuna.tsinghua.edu.cn/simple yt-dlp   # 清华
pip install -i https://mirrors.aliyun.com/pypi/simple yt-dlp     # 阿里
```

> 实测：`pypi.org` 根路径能返回 200，但 `/simple/` 会被重置。**只探 pypi 根路径会误判为可达**，
> 所以 `netcheck.py` 探的是 `/simple/yt-dlp/` 这个真实路径。

## 网络探测：按需触发，不要一上来全测

**默认不探测，直接下。** 网易云 / QQ / B 站在国内直连几乎总是通的；
开跑就探 10 个源 + 枚举代理，是把「可能出问题的那一个源」的排查成本，
摊到「本来就没问题的所有源」上。

同一次运行的实测耗时：

| 命令 | 耗时 |
|---|---|
| `netcheck.py --only netease` | **0.6s** |
| `netcheck.py --only bilibili` | **0.6s** |
| `netcheck.py`（全量 10 源 + 代理枚举） | **23s** |

**探测放在失败的那一步，不要放在流程开头。**

### 什么时候测什么

| 触发时机 | 测什么 | 命令 |
|---|---|---|
| 网易云下载失败 | 网易云组（解析器 + CDN） | `<py> <skill>/scripts/netcheck.py --only netease` |
| QQ 下载失败 | QQ 组（API + CDN） | `<py> <skill>/scripts/netcheck.py --only qq` |
| B 站下载失败 | B 站组（API + CDN） | `<py> <skill>/scripts/netcheck.py --only bilibili` |
| **要下 YouTube 之前**（唯一强依赖网络的源） | YouTube 组 + 代理枚举 | `<py> <skill>/scripts/netcheck.py --only youtube` |
| 装 yt-dlp / 取二进制之前 | pypi + github | `<py> <skill>/scripts/netcheck.py --only pip --only github` |
| 全面排障 | 全部源 + 代理 | `<py> <skill>/scripts/netcheck.py --all --proxy` |

`--only` 接的是**组名**（`netease` / `qq` / `bilibili` / `youtube` / `pip` / `github`），
组名会展开成该源真正需要的主机（API + CDN），不多探。

**代理枚举只在 YouTube 场景下自动跑**（只有它需要代理）。
其它源用不上代理 —— 每个候选的 CONNECT 往返 + 实连 TLS 是最贵的一段，
跟当前任务无关就不做。要强制枚举加 `--proxy`，要禁止加 `--no-proxy`。

### 探测结果怎么读

`netcheck.py` 分四层判定，**任一层失败即判定为不可用**：

| 层 | 失败意味着 | 典型症状 |
|---|---|---|
| DNS | 域名解析不了 | `dns_fail` |
| TCP | 端口不通 | `tcp_blocked` |
| TLS | **被墙的最典型特征** | `tls_blocked` |
| HTTP | 握手成功但请求被重置 | `http_blocked` |

**中国大陆连接 YouTube 的实测表现**：DNS 能解析、TCP 443 能连上、**TLS 握手超时**。
所以「`telnet` 得通」或「端口开着」完全不能证明 YouTube 可用——必须做 TLS 握手。

同理，`pypi.org` 根路径 200 但 `/simple/` 被重置。**只探根路径会误判**。

`http_blocked` 判定里，**4xx 算可达**（服务器回答了，就是通的），只有传输层失败才算被墙。
B站返回 412、CDN 返回 403/959 都是正常的——那说明请求到了服务器（见阶段 2）。

### 代理候选是怎么找的

按优先级自动枚举，全部**实测验证过**才采信：

1. 环境变量 `HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY`（含小写）
2. 系统设置：Windows 注册表 `Internet Settings` / macOS `scutil --proxy` / Linux `gsettings`
3. 常见本地代理端口：7890 / 7891 / 7892 / 7897 / 1080 / 1081 / 10808 / 10809 / 8888 / 20171 …

**端口开着不等于它是代理。** 本机的 code-server 之类就监听 8888，对任何请求回 404。
所以每个候选都要过一道 **CONNECT 验证**：发 `CONNECT www.youtube.com:443`，
要求返回 `HTTP/1.1 200`，否则标记 `skipped=not_a_proxy`。

## 平台 → 脚本 路由表

下表里的 <py> = ENV|pycmd 的值，<skill> = ENV|skilldir 的值。
**不要把这两处替换成字面量**，用环境识别阶段测出来的值。

| 音源平台 | 入口脚本 | 最佳用途 | 命令模板 |
|---|---|---|---|
| 网易云 | <skill>/scripts/netease.py | 320k MP3 / FLAC 母带，免登录 | <py> <skill>/scripts/netease.py --id <id> --label "<name>" --outdir "<dir>" |
| QQ 音乐 | <skill>/scripts/qq.py | 仅免费曲，128k MP3 | <py> <skill>/scripts/qq.py --mid <mid> --label "<name>" --outdir "<dir>" |
| B 站 | <skill>/scripts/bilibili.py | 冷门/现场/翻唱/中文二创；--audio 走 DASH 独立音轨；多 P 视频用 --page 选分 P | <py> <skill>/scripts/bilibili.py --bv <BV> --label "<name>" --audio --outdir "<dir>" |
| YouTube | <skill>/scripts/youtube.py | 新歌/官方 MV/地区独占；需代理+cookies | <py> <skill>/scripts/youtube.py --url "<url>" --outdir "<dir>" |
| mp4 → mp3 批转 | <skill>/scripts/convert_mp3.py | 已有 mp4 转 320k | <py> <skill>/scripts/convert_mp3.py --path "<glob>" --outdir "<dir>" --bitrate 320k |
| 大包切分卷 | <skill>/scripts/split_pack.py | 超交付体积上限时打包 | <py> <skill>/scripts/split_pack.py --indir "<dir>" --outdir "<dir>" --size <实测上限> |
| 网络深诊断 | <skill>/scripts/netcheck.py | 某个源失败后的定点排查 | <py> <skill>/scripts/netcheck.py --only netease |
| 跨源探测 | <skill>/scripts/probe.py | 只查不下载，看各源码率 | <py> <skill>/scripts/probe.py --query "<song>" |

**辅助模块**（被上面调用，不要单独跑）：<skill>/scripts/dl_common.py

**路由优先级**：网易云 320k → QQ（免费）→ B 站 DASH → YouTube。

网易云**解析器**不可用（`resolver_unavailable`）≠ 网易云不可用——
官方搜索 + 官方直连仍能出 128k 完整曲目，见阶段 0.5。
只有连直连也失败（只拿到试听片段 / 持续风控）时才换源。

> **别在同一个源上反复重试**：解析器 503 时每次都要等 5s+10s 退避，很慢。
> 走阶段 0.5 的降级链，比反复打解析器快得多。
## 阶段 0.5 — 网易云降级路径（解析器挂掉时）

> **这一节是 2026-12-06 实测重写的。** 之前只写了"直连"一条路，
> 且没提官方搜索 API——结果解析器一挂，连**找 id**都做不到，整条网易云路线直接死掉。

**2026-12-06 实测：GD Studio 解析器（music-api.gdstudio.xyz）持续 503**（`types=search` 和 `types=url` 全挂）。
但**网易云自家的接口还活着**，有两条独立的替代路径。

### 路径 A：官方搜索 API（找歌用）

解析器挂了以后，`https://music.163.com/api/cloudsearch/pc` **仍然可用**，
返回完整歌曲元数据（`id` / `name` / `ar` / `fee` / `dt`）。

```
GET https://music.163.com/api/cloudsearch/pc?s=<歌名>&type=1&limit=5
Referer: https://music.163.com/
→ {"result":{"songs":[{"id":…,"name":…,"ar":[{"name":…}],"fee":8,"dt":257600}]}}
```

字段对应：`id`=歌曲 id，`ar`=歌手数组，`fee`=版权位，`dt`=时长（毫秒）。

> **这条路径有严格频率风控**：连续请求会返回 `{"code":-462}`（风控页，不是数据）。
> 实测**首个请求常被拦，间隔 ~8~15 秒后重试即通过**。所以要用它就**串行 + 加间隔**，
> 不要并发、不要连续打。
>
> **别用 `http_json()` 判它死**：`http_json()` 会解析出 `code:-462` 的 JSON（不是 None），
> 看起来像"拿到了但没结果"。判据要看**响应的 `code` 字段和 `result.songs` 是否非空**，
> 而不是「有没有抛异常」。

**这是找歌 id 的首选降级路径**——比直连更可靠，因为直连要拿 id 必须先有 id。

### 路径 B：官方外链直连（取流用）

有了 id 之后，`https://music.163.com/song/media/outer/url?id=<id>&br=320`
能返回**真实 CDN 音频**（实测 `m801.music.126.net` 直链，`Content-Type: audio/mpeg`）。
`netease.py` 已内置此降级：解析器失败 → 自动改走直连 → 打印 `INFO|direct_fallback|<id>`。

### 直连的三个硬条件

| 条件 | 说明 |
|---|---|
| **UA 必须是 Android 移动端** | `Mozilla/5.0 (Linux; Android 10) ... Chrome/120 Mobile Safari/537.36`。桌面 UA 和 iPhone UA 都返回 JSON `{"code":-462,"verifyType":40}` 风控响应，**不是**音频 |
| **请求 br=320** | 直连实测 br=320 通过。br=128 反而不稳（同一时段被拦）——**不要改成 br=128** |
| **风控是瞬时的，但比搜索更严** | 搜索路径间隔 8~15s 能过；**直连路径实测连续 3 次（0s/15s/25s 间隔）全被拦**，靠脚本内置的 20s×4 次重试才拿到流。所以直连要**耐心重试**，一次失败不代表该曲不可下 |

### 直连的硬限制：受版权限制的曲目只给试听片段

网易云歌曲元数据的 `fee` 字段决定匿名客户端能拿到什么：

| fee | 含义 | 匿名直连结果 |
|---|---|---|
| `fee=8` | 免费 | **完整曲目**（实测 To the Moon & Back 342.4s） |
| `fee=0` | 免费（另一档标记） | **完整曲目**（实测 id=2723742604 拿到 257.6s 完整流） |
| `fee=1` | 受版权限制（VIP/付费） | **试听片段**（481115 bytes / 30.04s） |

**脚本已有两道拦截**：

1. **提前拦截**：元数据 `fee=1` 时，直连只会给试听片段，脚本**不去下载**，
   直接报 `FAIL|<id>|<name>|vip_preview_only (...)` —— 明确说明「匿名直连给的是
   30 秒试听，不是整首」，并指向 `bilibili.py --audio`。
2. **时长校验兜底**：万一元数据拿不到（`fee` 未知），直连下到试听片段时报
   `FAIL|<id>|<name>|duration mismatch got=30.0s want=283.5s` 并拒绝落盘。

看到这两个 FAIL 都**如实报告该曲在此源不可得**，然后看**其它平台是否有该曲的合法完整版**
（例如某平台提供免费完整版）——**不要试图绕过平台的版权判定**。

> 前提：**解析器能出流时不受 fee 限制**。实测 `fee=1` 的曲目（id=1945895725）
> 经解析器仍拿到完整 320k。`fee=1` 只约束**匿名直连**这条路，所以拦截只发生在
> 「解析器已经挂了、正要改走直连」的时刻。

### 直连拿到的真实码率一定低于请求值

**直连拿到的是 128k，不是 320k。** 实测 br=320 请求返回的流：
`ffprobe` 报 `bit_rate=128000`、4122375 bytes / 257.6s。
脚本会实测并如实报告：`INFO|br_mismatch|requested=320k actual=128k`，`OK` 行报 **128k**。
**不要把请求值当音质证明。**

> 结论：**要真 320k 母带只能靠解析器**（或换源）。直连能给的是「完整曲目 + 128k」。
> 对绝大多数「下载来听」的需求这够用了；明确要无损/320k 时才值得为解析器多花时间。

### 什么时候值得试直连

解析器 503 之后**值得试**（成本 ~1 分钟起，因为要等风控窗口），但 VIP 曲大概率拿不到完整版。
5 首以上批量任务不要指望直连——直接切 B 站 DASH 更稳。

### 降级链总览

```
解析器 (gdstudio)  ──503──▶  官方搜索 API (cloudsearch/pc)  →  拿到 id
                                                             │
                                                             ▼
                                                    官方外链直连 (outer/url)  →  128k 完整曲目
                                                             │
                                                    仍失败 / 只有试听 ──▶  换到有合法完整版的源
```

---

## 阶段 1 — 探测（不下载任何字节）

**这一步就是网络探测的入口。** `probe.py` 本身就会打各个源的搜索接口 ——
某个源返回空/超时，就是该源的探测时机，直接针对性排查，不必回头全测一遍。

```bash
<py> <skill>/scripts/probe.py --query "Post Malone Psycho" --max 5
```

```
NETEASE|540596309|Psycho|Post Malone/Ty Dolla $ign|220.3|320
NETEASE|1411586102|Psycho|Red Velvet|210.6|320
QQ|002GphC603hRhW|Psycho|Post Malone/Ty Dolla $ign|221|0|104003
QQ|004F5cLo1RxJFx|Psycho|Ship Wrek/LZRD/Post Malone/Ty Dolla $ign|202|1|0
BILI|BV1MW411u7MT|【Post Malone / Ty Dolla $ign】《Psycho》高清MV中英双字|03:57
```

字段含义：

- `NETEASE|<id>|<name>|<artist>|<时长秒>|<可得码率>`——`br` 是**实际能拿到的**，不是请求值；**`br=?` 表示未知**（走官方搜索 API 时该 API 不报码率，≠ 没有 320k）
- `QQ|<mid>|<name>|<singer>|<时长秒>|<free 0/1>|<vkeyResult>`——`free=0` 或 `104003` = VIP，跳过
- `BILI|<bv>|<title>|<时长>`——标题是 HTML 转义过的，需要人眼判断

### 同名怎么办

候选按平台返回的顺序取用。**第一个通过下面全部核对的就是最终答案**——
用户没规定码率时，不要为了"挑更高码率"横向比较，也不要下载多个候选再挑：

1. **artist 必须对得上**（可含 feat.，但不能是别人翻唱）
2. **时长与官方相差 ≤ 2s**
3. 标题排除 `伴奏` `instrumental` `off vocal` `karaoke` `cover` `翻唱` `降调` `加速` `nightcore` `歌单` `合集` `现场` `混音` `remix` `dj` `live` `mashup` `bootleg` `type beat` `钢琴独奏` `原琴演奏` `独立演奏` 等**版本标记**
4. **用户点名了某个版本 → 该版本不排除**：查询里带 `DJ` `live` `翻唱` `伴奏` `remix` 等标记时，用户要的就是那个版本，**带同标记的候选反而优先**（"九万字 DJ" 要的是 DJ 版，不是原版）。只豁免**用户点名的那一个**标记，其余标记照常排除
5. 多个候选都通过核对 → **取第一个**（平台排序即相关度排序），**不比码率**
6. 一个都没通过核对 → **问用户**，列出 2~3 个候选（歌名 + 歌手 + 时长 + 码率）

> **"取第一个"不等于"拿第一条就下"。** 第一条可能根本是别的歌（见下面两个实测坑）。
> 正确顺序是：**先过核对 → 过了就停**。核对没过才往下看下一个。
> 用户明确说了码率（"要 320k""要无损"）时，改为横向比码率再选。

> **实测坑**：网易云搜 `Psycho`，第一条是 Russ 的 `Psycho, Pt. 2`，第二条是 Red Velvet 的
> `Psycho`，**Post Malone 的排第三**。搜 `Post Malone Psycho` 才第一条命中。
> 搜中文歌名更常见翻唱/伴奏。**先看 artist 字段，别拿第一条直接下。**

> **实测坑**：B 站搜 `Dont Let Me Down Illenium`，第一条是**伴奏版**。
> 关键词里的 `'` 会让搜索返回空——去标点重搜（`Dont`）常常就命中了。

## 阶段 2 — 下载

### 网易云（默认首选）

```bash
# 320k MP3
<py> <skill>/scripts/netease.py --id 540596309 --label "Psycho" --outdir "<outdir>"

# 无损 FLAC
<py> <skill>/scripts/netease.py --id 540596309 --label "Psycho" --outdir "<outdir>" --flac

# 按关键词（取搜索第一条，回报里会打印 PICK，自己核对 artist）
<py> <skill>/scripts/netease.py --query "Post Malone Psycho" --label "Psycho" --outdir "<outdir>"

# 批量清单：每行 `歌曲id或关键词|文件名`
<py> <skill>/scripts/netease.py --manifest list.txt --outdir "<outdir>"
```

输出 `OK|id|label|srcBr|dstMB|duration|format`。`srcBr` 是**源码率**。
源就是 MP3 时**直接落盘不重编码**（避免二次损失）；只有 FLAC 才转 MP3。

**什么时候会降级**：有些歌没有 320k 母带，接口会回 128/192。脚本如实打印，别把它说成 320k。

### 大文件必须靠断点续传（脚本已内置）

FLAC 单曲 20–45MB，**连接中途断开是常态**，不是意外。实测同一首 FLAC 连下三次：
26.6MB 断、24.2MB 断、33.2MB 断 —— 每次长度都不同。

没有 Range 续传时，每次重试都从 0 字节重来，**永远下不完**。
`http_stream_to_file()` 已内置 Range 续传（保留 `.part`、带 `Range: bytes=N-` 接着写），
并把「有进展的轮次」和「卡死的轮次」分开计数 —— 早期版本把成功的部分续传也当成失败重试，
结果 20MB 文件在 5.6MB 就放弃了。

> **不要绕过脚本手写下载循环。** 手写几乎必然退化成「从头重下」。

**下载失败时**：`<py> <skill>/scripts/netcheck.py --only netease`（只探网易云组，0.6s）。

### QQ 音乐（仅免费曲）

```bash
<py> <skill>/scripts/qq.py --mid 003hWm6O1QSJIK --label "Moshi Moshi" --outdir "<outdir>"
```

- `OK|...|128k|...` = 正常，源头就 128k
- `FAIL|...|qq_no_url|result=104003|vip_or_paid` = 该曲在此源受版权限制，**不要重试**，如实报告并看其它平台是否有合法完整版
- **GUID 必须是 `10000`**。换成别的值，同一首歌返回空 purl。不要「随机化」。

**下载失败时**：`<py> <skill>/scripts/netcheck.py --only qq`（只探 QQ 组，0.6s）。

### B 站

```bash
# 只要 mp3（走 DASH 独立音轨）
<py> <skill>/scripts/bilibili.py --bv BV1gYNd6dELi --label "Goodbye" --audio --outdir "<outdir>"

# 要 mp4（muxed）
<py> <skill>/scripts/bilibili.py --bv BV1gYNd6dELi --label "Goodbye" --video --outdir "<outdir>"

# 只搜索，拿候选
<py> <skill>/scripts/bilibili.py --search "Dont Let Me Down Illenium"

# 批量清单：`链接或BV|文件名`
<py> <skill>/scripts/bilibili.py --manifest list.txt --audio --outdir "<outdir>"
```

**要 mp3 就必须走 DASH 音轨。** 实测同一视频：

| 来源 | 音频码率 |
|---|---|
| html5 muxed 720P mp4 | 186 kbps AAC |
| html5 muxed 360P mp4 | **64 kbps AAC** |
| **DASH 独立音轨（`fnval=16`）** | **67 ~ 322 kbps** |

下 mp4 再转，等于拿 64k 硬撑到 320k。

**下载失败时**：`<py> <skill>/scripts/netcheck.py --only bilibili`（只探 B 站组，0.6s）。
注意 B 站 API 返回 **412 不是被墙**，是缺 buvid3 cookie（脚本自动处理）。

### YouTube（**唯一需要预检的源**）

```bash
# 只探路，不下载
<py> <skill>/scripts/youtube.py --id dQw4w9WgXcQ --probe

# 下载（脚本自己会跑完整降级链）
<py> <skill>/scripts/youtube.py --url "https://www.youtube.com/watch?v=..." --outdir "<outdir>"

# 指定代理
<py> <skill>/scripts/youtube.py --url "..." --proxy http://127.0.0.1:7890 --outdir "<outdir>"

# 带 cookies（过 bot 校验）
<py> <skill>/scripts/youtube.py --url "..." --cookies-from-browser edge --outdir "<outdir>"
```

**下 YouTube 前必跑**：`<py> <skill>/scripts/netcheck.py --only youtube`
（YouTube 是唯一强依赖网络的源，这条命令会自动带上代理枚举，
输出的 `use_proxy=` 就是脚本要用的那个代理）。

脚本内部按这条**降级链**尝试，每一步都会打印 `TRY|<策略>`：

1. 直连
2. 每个探测到的代理（env → 系统设置 → 常见本地端口）
3. 每个代理 × 浏览器 cookies（edge / chrome / brave / firefox）
4. 每个代理 × 备用 player client（`android` / `ios` / `tv` / `web_safari`）

错误会被归类成可行动的码：

| 分类 | 含义 | 下一步 |
|---|---|---|
| `network` | TLS/连接被重置 | 走代理，或改用 B 站 / 网易云 |
| `bot_check` | `Sign in to confirm you're not a bot` | 加 `--cookies-from-browser` |
| `private` / `unavailable` | 私有 / 已删除 | 跳过，报告 |
| `members_only` | 会员专属 | 跳过，报告 |
| `age_restricted` | 年龄限制 | 需要登录 |
| `geo_blocked` | 地区封锁 | 需要对应地区代理 |
| `rate_limited` | 429 | 等几分钟再试 |

**不要在 YouTube 上死磕。** 它的可达性取决于网络环境，不是你的操作有问题。
探到 `network` 就直接转 B 站 / 网易云，并在回报里说明为什么换了源。

## 阶段 3 — 校验（每条都做）

```bash
ffprobe -v error -select_streams a:0 \
  -show_entries "stream=codec_name,bit_rate,sample_rate,channels" \
  -show_entries "format=duration,size" -of default=noprint_wrappers=1 "$file"
```

| 检查 | 判据 |
|---|---|
| 时长 | 与探测值相差 ≤ 2s。**差得多就是下错版本/半截文件** |
| 声道 | `channels=2`。单声道要么是搬运假货，要么原始录音如此 |
| 码率 | 报**源**码率；转码后的 320k 不是音质证明 |
| 体积 | < 1KB 判失败；与接口返回的 `size` 相差 > 2% 判失败 |

脚本内部已经做了这些校验（时长、声道、容器头、体积），失败会打印 `FAIL|...|reason`。

### 独立的 mp4 → mp3 批量转换

```bash
<py> <skill>/scripts/convert_mp3.py --path "<glob>" --outdir "<outdir>" --bitrate 320k
```

脚本内部做的校验（别拿掉）：输出 < 1KB 判失败、源/目标时长差 > 2s 判失败、
已存在默认跳过（加 `--overwrite` 才覆盖）。

## 阶段 4 — 交付（把文件交到用户手上）

**下载完 ≠ 交付成功。** 交付通道有单文件体积上限，超限会被**静默拒绝**：
文件在磁盘上好好的，但客户端收不到卡片，而且**不报任何错**。

### 上限是环境相关的，每次自己测

以下是**某一个环境**（2026-11-12 本沙箱）的实测值，**只作参考，不是常量**：

| 单个文件 | 该环境下的结果 |
|---|---|
| 347 MB | ❌ 被拒（drive 查不到节点，客户端无卡片，无报错） |
| 77 MB | ✅ 上传成功 |
| 58 MB | ✅ 上传成功 |
| 40 MB | ✅ 上传成功 |

**换沙箱、换运行时、换账号，这个数字完全可能不一样。**
不要把任何一次测出来的体积当成常量写下来。

**测法（一次就够，之后按测出来的值走）**：

1. 拿一个接近典型体积的文件，按正常方式交付
2. `drive files search` 查节点 —— **查不到就是没过**
3. 过了 → 这个体积在本环境可用；没过 → 调小再试一次

**测出来的上限永远比任何内置默认值可靠。**

### 优先逐个交付原始文件，别急着打包

12 首 = 12 个卡片，用户点开就能试听、拖下来就能用。
压成一个大包 = 用户还得下载分卷 + 跑合并脚本，多一堆步骤换一个好听的名字。

**除非用户明确要「一个包」，否则逐个交付。**
（逐个交付的每个文件也要在本环境测过能传上去；多数情况下单曲体积远低于上限。）

### 确实要打包时用分卷

```bash
# --size 按你刚测出来的上限取，不要用内置默认值当上限
<py> <skill>/scripts/split_pack.py --indir "<album dir>" --outdir "<outdir>" --make-zip --size <实测上限>
```

生成 `X.zip.partN` + 三个合并脚本：

| 文件 | 平台 | 用法 |
|---|---|---|
| `合并-X.zip.py` | 任意（Python 3.8+） | **首选**：`python3 合并-X.zip.py`，零配置 |
| `合并-X.zip.bat` | Windows | 双击 |
| `合并-X.zip.sh` | mac / Linux | `sh 合并-X.zip.sh` |

三个脚本都会**校验字节数**，下载不全当场报错，而不是给用户一个坏包。
Python 版还额外做了三件事：**自己找分卷**（同目录任意 `*.partN` 都能认）、
**按数字排序**（part10 排在 part2 之后，不会插到 part1 和 part2 中间）、
**校验 MD5**（合并完打印出来，方便和原始文件对账）。
它默认**拒绝覆盖**已存在的输出文件（要覆盖加 `--force`），
分卷缺号时报 `missing part(s): ...` 并以非零码退出。
（`--make-zip` 用 `ZIP_STORED`：FLAC 本身已压缩，再 deflate 只是白费 CPU。）

### 交付后必须验证上传成功

```bash
mavis({ command: "drive files search", args: { keyword: "<文件名片段>" } })
```

**查不到节点 = 没传上去**，不是客户端渲染问题。

> **`drive files search` 的坑**：带 `source=AgentDeliverable` 过滤 + 带点的关键词
> （如 `X.zip.part2`）会返回 0 条，但节点**确实存在**。
> 查不到时**换宽泛关键词重查**（如只搜 `X`），别直接判定上传失败 ——
> 我曾据此误报「分卷也没传上去」，实际全都在。

### 交付前清点中间产物

zip、分卷、合并脚本、临时目录、重复副本 —— 这些**不算交付物**，留在工作区只是占空间。
交付完就删，并跟用户说清楚删了什么。

## 阶段 5 — 回报

每条至少写清：

```
歌名   源(网易云/QQ/B站/YouTube)   源码率   时长   体积   路径
```

如果有换源、降级、代理、cookies 介入，另起一段说明**换成了什么、为什么**。
不要把 128k 说成 320k，也不要把「转码成 320k」说成「320k 音质」。

**用户没指定码率时，回报里如实写源码率即可**（如「B站 DASH 176k」），
不需要额外解释「为什么不是 320k 母带」——只有换源或降级才需要另起一段说明。

**曲名对不上时要查官方曲目表，不要靠搜索命中猜。**
实测：用户要「Phigros 第九章的 Destroy Signals」，第九章官方 12 首里**根本没有这一首**，
最接近的是 technoplanet 的「Desultory Signals」。搜索命中全是无关结果，
**唯一可靠的是官方曲目名单**（公告 / 百科 / 游戏内图鉴）。

## 音源实况（2026-12-06 实测，环境相关）

**这张表是某一次沙箱环境的快照，不是常量。** 换网络、换时间、换机房都要重测。
本机（境内沙箱，无代理）的实测结果：

| 源 | 网络 | 解析/取流 | 实测结论 |
|---|---|---|---|
| **网易云** | `ok`（`netease` HTTP 503 / `netease_cdn` HTTP 403） | **第三方解析器全挂**；官方搜索 + 官方直连可用 | 降级链能出 **128k 完整曲目**（免费曲）；受版权限制的曲只给试听片段 |
| **QQ 音乐** | `ok`（API 200 / CDN 403） | 免费曲可下（`M500` 128k） | **热门曲多受版权限制**（`result=104003`）→ 如实报告；免费曲实测可下（128k / 3.13MB） |
| **B 站** | `ok`（API 412 / CDN 959，412 与 959 均为正常应答） | DASH 独立音轨可下 | **最稳的源**；实测 66k~322k 都有，码率取决于 UP 主上传的母带 |
| **YouTube** | **`tls_blocked`** | yt-dlp 报 `SSL_ERROR_SYSCALL` | **不可用**（TLS 握手超时）。无代理时直接跳过；`--only youtube` 会自动枚举代理 |
| **GitHub** | **`http_blocked`** | — | 下载 release 资产会失败 |
| **pip** | `ok`（HTTP 200） | — | 装包正常 |

**代理枚举**：本机只有 `127.0.0.1:8888` 在监听，但它是本地 dev server，
`netcheck` 判定 `skipped=not_a_proxy`（CONNECT 验证不过）。
所以 **YouTube 在本环境没有可用代理**，不要在它身上死磕。

> `netcheck.py --all` 全量探测约 23s；`--only <组>` 约 0.6s。
> **别在流程开头全测**——网易云/QQ/B站在境内几乎总是通，
> 探测应该放在失败的那一步。

## 音源路由优先级

**优先级不是死的。** 具体需求可以直接翻盘：

| 需求 | 首选 | 原因 |
|---|---|---|
| 要无损 / 最高音质 | **网易云 FLAC**（`--flac`） | QQ 匿名不给 FLAC，B站没有 |
| 普通 mp3 | 网易云 320k | 一次到位 |
| 网易云灰色 / 搜不到 | QQ（先看是否免费）→ B站 → YouTube | |
| 现场版 / 翻唱 / 中文二创 / 冷门 | **B 站** | 这些版本网易云和 QQ 基本没有 |
| 新歌 / 官方 MV / 地区独占 | **YouTube** | 但需要代理 + cookies |
| 要视频画面 | B站 mp4 | |
| QQ 显示 VIP | **不要重试**，如实报告 | 匿名永远拿不到；换源只找合法完整版 |
| **网络不通 / YouTube 被墙** | 网易云 / QQ / B站 | 别在死路上耗时间 |

## 不可假设清单（防刻板）

| 不能假设 | 实际可能 | 怎么探测 |
|---|---|---|
| **网络要先全测一遍** | 国内直连网易云/QQ/B站几乎总是通 | **别预检**；失败的那一步再 `netcheck.py --only <组>` |
| YouTube 能直连 | 大陆通常被墙 | `netcheck.py --only youtube`（下之前必测） |
| TLS 通了就能用 | 握手成功但请求被重置 | `netcheck.py` 探真实路径 |
| 端口开着就是代理 | 本地 dev server 也开 8888 | CONNECT 验证（只在 YouTube 场景自动跑） |
| pypi 能装 yt-dlp | `/simple/` 可能被重置 | 用镜像 |
| 有 yt-dlp | 没装 / 不在 PATH | `netcheck.py --only youtube` 的 `TOOL\|yt-dlp` 行 |
| 有 ffmpeg | 没装 / 不在 PATH | `dl_common.find_tool()` 已做多路径查找 |
| B站 API 能用 | 缺 buvid3 会返回 412 | 脚本已自动处理 |
| 网易云一定有 320k | 部分歌只有 128/192 | 读接口返回的 `br` |
| QQ 有 320k | 匿名只有 128k，VIP 直接拒绝 | `probe.py` 的 `free` 字段 |
| 搜索第一条就是原唱 | 经常是翻唱/伴奏/降调 | 核对 artist + 时长 |
| 用户默认要最高码率 | 只说"下载 X"时，要的是**正版原唱能听** | 没指定码率就取第一个通过核对的候选（阶段 1） |
| 下载目录在 D 盘 / ~/Downloads | 任意路径 | `dl_common.resolve_download_dir()` |
| 大文件一次能下完 | 连接中途断是常态 | Range 续传（脚本已内置） |
| 下载完就是交付完成 | 超体积会被**静默拒绝** | 按本环境实测上限控制体积；查 drive 节点验证 |
| drive 查不到 = 没传上去 | 带 `source=` + 带点关键词会误报 0 条 | 换宽泛关键词重查 |

## 常见错误

| 现象 | 原因 | 修法 |
|---|---|---|
| 网易云解析器整体 503（连 search 都挂） | GD Studio 上游故障，实测持续数小时 | 走阶段 0.5 的直连降级；VIP 曲拿不到就切 B 站 |
| 直连下到试听片段（duration mismatch got=30.0s） | 该曲 fee=1，匿名只给试听 | 如实报告；可换到**有合法完整版**的源，不要绕过校验 |
| `FAIL|...|vip_preview_only` | 同上，但脚本在下载前就拦下了 | 同上：换源，不要绕过 |
| `ENV|net|<源>|ok` 但实际下不动 | env_check 的探测曾经**永远返回 ok**（tls_probe 返回 dict、http_reachable 返回 tuple，两处都被当成布尔值） | 已修复：现在按 dict 的 tls 字段和 tuple 的可达性判定；`blocked` 才换源 |
| `ENV|net|netease|ok|http HTTP 503` | 解析器活着但上游在报错（可达 ≠ 可用） | 解析器 503 时走阶段 0.5 的官方搜索 + 直连降级链 |
| 直连返回 JSON code=-462 | UA 不是 Android 移动端 | 换 Android UA；并重试（风控瞬时） |
| OK 行报的码率低于请求的 br | NetEase 实际只给了低码率流 | 脚本已如实报告实测码率；别把请求值当音质 |
| 并发请求让解析器更快挂 | 高频调用触发上游限流 | **串行，一首一首来**；批量任务用 manifest 顺序执行 |
| `FAIL|...|no url (track may be region-locked or removed)` 但该歌其实能下 | **解析器 503 被误判成「该曲无 URL」**（实测 2026-12-05：gdstudio 的 `types=url` 返回 nginx 503，同时 `types=search` 正常） | 新版 netease.py/probe.py 已对 5xx 做 5s→10s 退避重试；仍失败时看是否报 `resolver_unavailable` → 直接切 B 站 |
| 网易云整批失败，但 `probe.py` 之前明明打印过 `br=320` | 解析器与媒体 CDN 是两台机器，解析器活着不代表 CDN 通 | 阶段 0 的 `ENV|net|netease_cdn` 单独探 CDN |
| QQ 全部 `result=104003` | 该曲在这些源受版权限制 | 不重试，如实报告并换到有合法完整版的源 |
| B 站 `--audio` 下到 126k / 133k | 该 UP 的音轨本来就是低码率 | 换 BV 或换源；不要谎报 320k |
| 为比较码率把多个候选都下载了一遍 | 把"选源"当成了"竞码率" | 用户未指定码率 → 第一个通过核对的候选直接下；要比码率先用 playurl API 量（不下载字节），见 edge-cases 第一节 |
| B站接口返回 412（HTML 页面） | **缺 buvid3 cookie** | 脚本自动获取；手工调 API 必须带 `Cookie: buvid3=...` |
| B站接口带 Referer 就 412 | **Referer 会触发风控** | JSON API **不要**带 Referer；媒体下载**要**带 |
| `SSL_ERROR_SYSCALL` / `TLS handshake timed out` | 被墙 | 走代理，或换源 |
| `Sign in to confirm you're not a bot` | YouTube 风控 | 先换 player client；只有用户明确授权后才用 `--cookies-from-browser` |
| `qq_no_url\|result=104003` | QQ VIP | 不要重试，换源 |
| `netcheck` 报 `skipped=not_a_proxy` | 该端口不是代理 | 用真实代理端口 |
| `pypi install` 卡住/重置 | pypi 被挡 | 用清华/阿里镜像 |
| 网易云直连接口只回 128k | 匿名权限就是 standard | **直连实测 100% 是 128k**，如实报告；真 320k 只能靠解析器 |
| 网易云 `outer/url` 返回 404 | 该端点已废弃 | 不要再用 |
| 直连返回 JSON `{"code":-462}` | **风控，非端点废弃** | 间隔 18s 重试（脚本内置 5 次退避）；一次失败不代表不可下 |
| 官方搜索 `code:-462` 但看着"有响应" | 风控页是合法 JSON，`http_json()` 不报错 | 判据看 `result.songs` 非空 + `code` 字段，别看有无异常 |
| `size mismatch got=... want=...` | 连接中途断开 | 脚本已自动 Range 续传；仍失败再换源 |
| `Invalid cross-device link` (EXDEV) | 临时目录与输出目录跨文件系统 | 脚本已把 staging 建在 outdir 内 |
| QQ vkey 返回空 purl | guid 不是 `10000`，或曲目 VIP | 固定 `10000`；`104003` 就换源 |
| 拿到的 m4a 只有 96k | `C400` 是 AAC 档 | 显式请求 `M500`（128k MP3） |
| 下载的文件比预期短 | 半截 / 不同版本 | ffprobe 对时长，>2s 判失败 |
| 把 128k 源转成 320k 还说是 320k | 只看输出码率 | 报**源**码率 |
| 客户端收不到文件卡片 | 单文件超交付体积上限 | 逐个交付，或按实测上限定分卷大小 |
| `drive files search` 查不到节点 | 关键词带点 + source 过滤会误报 | 换宽泛关键词重查 |

## GUI 路线（最后手段）

GUI 路线需要 **computer-use MCP**（屏幕控制类工具）。**多数环境没有这个工具。**

开工前先确认工具在不在：

```
search({ query: "computer" })      # 或在工具列表里找 computer-use / windows-computer
```

- 找不到 → **直接说「当前环境没有 computer-use，GUI 路线不可用」**，走接口或请用户手动下载。
- 找到了，也要先做一次视觉能力自检（能否看到截图），再决定是否把流程交给它。
- **不要**在没确认工具存在时，写一段「我会打开浏览器点击……」的计划——那是空头承诺。

详细的 GUI 流程（浏览器坐标换算、广告劫持处置、版权拒绝规则）见
`references/gui-fallback.md`。**接口路线能解决的事情，不要开浏览器。**

## 文件

- `scripts/env_check.py` —— **阶段 0 环境识别**（OS / py / ffmpeg / yt-dlp / 输出目录可写性与余量 / 各源可达性 / 平台→脚本路由）
- `scripts/dl_common.py` —— 共享库：HTTP（**含 Range 断点续传**）、代理发现、ffprobe、下载目录解析、buvid3
- `scripts/netcheck.py` —— **按需**网络诊断（四层判定 + 组名展开 + 代理枚举仅 YouTube 触发）
- `scripts/probe.py` —— 跨源探测，只读不下载；网易云解析器挂时自动走官方搜索 API
- `scripts/netease.py` —— 网易云 320k MP3 / FLAC；**内置解析器→官方搜索→官方直连三级降级**
- `scripts/qq.py` —— QQ 免费曲 128k MP3
- `scripts/bilibili.py` —— B 站 DASH 音轨 → MP3 / muxed MP4
- `scripts/youtube.py` —— YouTube，**带网络降级链**
- `scripts/convert_mp3.py` —— 独立的 mp4 → mp3 批量转换
- `scripts/split_pack.py` —— 大包切分卷（`--size` 自定分卷大小）+ 生成 Python / Windows / macOS-Linux 合并脚本
- `scripts/merge_parts.py` —— 零配置合并器本体（split_pack.py 会把它复制到分卷旁边）

## 参考

- `references/network.md` —— 网络环境详解：被墙的四种表现、代理配置、yt-dlp 各平台安装
- `references/environment.md` —— **跨 agent / 跨 OS 部署与执行手册**（skill 装在哪、环境识别测什么、硬性规则、各运行时能力差异、跨环境故障表）
- `references/edge-cases.md` —— 边界情况手册：换源决策、版本错配、GUI 兜底规则
