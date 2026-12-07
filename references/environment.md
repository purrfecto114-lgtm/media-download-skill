# 跨 agent / 跨 OS 部署与执行手册

这个 skill 会被装进很多种 agent 运行时，跑在很多种操作系统上。本文件是
**安装方和调用方的共同约定**，SKILL.md 的阶段 0 是它的执行入口。

## 1. skill 装在哪：不要假设路径

| agent 运行时 | 常见安装位置（仅示意，**必须实测**） |
|---|---|
| Claude Code | ~/.claude/skills/<name>/ 或项目内 .claude/skills/<name>/ |
| Cursor | ~/.cursor/rules/ 或项目内 .cursor/ |
| Codex CLI | ~/.codex/ 或项目内 .codex/ |
| MCode / Mavis | ~/.mavis/skills/ 或工作区 .skills/<name>/ |
| Gemini CLI | ~/.gemini/ 或项目内 .gemini/ |

**唯一可靠的获取方式**：让阶段 0 的 env_check.py 打印 ENV|skilldir。
它的实现是 dirname(dirname(abspath(__file__)))——即脚本所在目录的上一级，
**跟调用方的 cwd 无关**，所以在任何目录下执行都拿得到正确路径。

    # 从任意目录执行都可以；路径以脚本自身位置为准
    python3 <skill>/scripts/env_check.py --json

## 2. 环境识别要测什么、为什么

env_check.py 输出 10 类事实：

| 项 | 决定什么 |
|---|---|
| ENV agent | 当前 agent 运行时；决定用哪套执行规范、能不能开 GUI |
| ENV os | 路径分隔符、可用工具、默认下载目录 |
| ENV shell | 命令该用 POSIX 还是 PowerShell 语法 |
| ENV py / ENV pycmd | **解释器命令词**；Windows 通常是 python 或 py -3 |
| ENV tool ffmpeg | 决定 FLAC→MP3 / mp4→MP3 转码是否可行 |
| ENV tool yt-dlp | 决定 YouTube 路线是否可行 |
| ENV skilldir | 所有脚本路径的根 |
| ENV outdir | 输出目录 + 可写性 + 剩余空间 |
| ENV net 源 | 该源此刻是否可达（**解析器与媒体 CDN 分开探**）；取值 ok / blocked / unknown，detail 带 HTTP 状态码 |
| PLAN 平台 | 可直接粘贴的完整命令 |

**ENV|net 的三个取值不是同义词**：

| 取值 | 含义 | 该怎么做 |
|---|---|---|
| ok | TLS 握手成功**且** HTTP 请求有应答 | 可以用 |
| blocked | TLS 握手失败 | **直接换源**，不要重试 |
| unknown | TLS 成功但请求层失败 | 可能超时或路径被拦，跑 netcheck.py --only <组> 定位 |

detail 里出现 http HTTP 503 表示**可达但上游在报错**——解析器活着不等于能用，
这时走 SKILL.md 阶段 0.5 的降级链。

## 3. 跨环境硬性规则

1. **解释器命令词不写死**。Windows 没有 python3；某些精简 Linux 只有 python。永远用 ENV|pycmd。
2. **路径不写死**。不要出现 /workspace、/tmp、~、盘符。输出目录用 ENV|outdir
   （来自 resolve_download_dir()：浏览器下载目录 → OS 约定 → ~/Downloads）。
3. **shell 语法不写死**。管道、&&、重定向在 cmd.exe / PowerShell / POSIX 下各不相同。
   **一次调用只跑一条命令**，需要串联就多次调用。
4. **不用 heredoc**。python - <<EOF / cat > f <<EOF 在 Windows 不可用。
   多行脚本用 write 工具落盘成 .py 再 python <file>。
5. **显式 --outdir**。不同 agent 的 cwd 不同，隐式目录会让用户找不到文件。
6. **路径转义**：JSON 字符串里 Windows 路径写成 C:\\Users\\...；
   传给 shell 时正斜杠 C:/Users/... 通常更省事（Windows Python 接受正斜杠）。
7. **PowerShell 调用运算符**：路径含空格时必须加 &，即 & "C:\path\x.py"。

## 4. agent 运行时的能力差异

| 能力 | 备注 |
|---|---|
| 直接执行 shell | 几乎所有 CLI agent 都支持 |
| 读写工作区文件 | 支持，但 cwd 各异 → 一律用绝对路径 |
| GUI / computer-use | **部分运行时没有**；没有则 GUI 路线不可用，走接口或请用户手动下载 |
| 浏览器自动化 | 仅部分运行时提供；优先用接口路线 |
| 后台长任务 | 有的运行时不支持常驻进程；长下载用分段 + 续传 |

## 5. 网络前提（各源在大陆网络的表现）

| 源 | 直连 | 备注 |
|---|---|---|
| 网易云（解析器 + CDN） | 通常通 | 解析器会间歇 503；CDN 与解析器是两台机器，分开探 |
| QQ 音乐 | 通常通 | 但热门曲多为 VIP，匿名拿不到（result=104003） |
| B 站 | 通常通 | API 缺 buvid3 会返回 412（脚本自动处理） |
| YouTube | **通常被墙** | DNS 通、TCP 通、TLS 握手超时；必须先 netcheck.py --only youtube |

YouTube 走不通时不要硬磕：直接转 B 站 / 网易云，并说明换源原因。

## 6. 交付通道的体积上限是环境相关的

单个交付文件超过环境上限会被**静默拒绝**（文件在磁盘上，用户却收不到卡片，且不报错）。
上限随沙箱、运行时、账号而变，**每次自己测**：

1. 拿一个接近典型体积的文件按正常方式交付
2. 在 drive 里查节点——查不到就是没过
3. 过了 → 这个体积本环境可用；没过 → 调小再试

实测过的参考值（**仅参考，不是常量**）：某个沙箱 77 MB 可传、347 MB 被拒。

## 7. 常见跨环境故障

| 症状 | 原因 | 修法 |
|---|---|---|
| python3: command not found | Windows / 精简发行版 | 用 ENV|pycmd（python 或 py -3） |
| SyntaxError: invalid escape sequence | 脚本被 python 2.x 执行 | 确认 ENV|py ≥ 3.8 |
| & 报错 / 路径被截断 | PowerShell 里路径含空格未加 & | & "完整路径" |
| 交付时文件「消失」 | 单文件超体积上限被静默拒 | 逐个交付；超限就分卷 |
| 命令在别的 agent 里报 No such file | 照抄了相对路径或 /workspace | 用 ENV|skilldir 拼绝对路径 |
| 找不到「下载」目录 | agent cwd ≠ 用户下载目录 | 显式 --outdir 并在回报里给绝对路径 |
