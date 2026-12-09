# media-download

> 面向 AI Agent 的多源音频/视频下载 skill：先探测、再选源、最后下载并逐条校验。
> 支持 Windows / macOS / Linux，脚本纯 Python 3 标准库实现（无需 pip 依赖）。

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![tests](https://github.com/purrfecto114-lgtm/media-download-skill/actions/workflows/tests.yml/badge.svg)](https://github.com/purrfecto114-lgtm/media-download-skill/actions/workflows/tests.yml)

[English](README.md)

## 这个 skill 解决什么问题

让 Agent 在**多个音源之间自动选路**，而不是只会调一个下载接口：

- **先探测**：网易云 / QQ 音乐 / B 站 / YouTube 同时给候选，只下载字节为 0 的那一层
- **再选源**：按「artist 对得上 + 时长与官方差 ≤2s + 非伴奏/翻唱/降调」三道核对挑第一个匹配
- **最后下载**：Range 断点续传（连接中途断开是常态，不是意外）
- **逐条校验**：`ffprobe` 验时长、声道、体积；报**源码率**，不报转码后的码率

## 安装

把 skill 目录放进你的 agent 运行时的 skills 目录：

```bash
# Claude Code / MCode / Cursor / Codex 等运行时
git clone https://github.com/purrfecto114-lgtm/media-download-skill.git     ~/.claude/skills/media-download
```

skill 根目录就是含 `SKILL.md` 的那一层。所有脚本都从自身位置推导路径，
所以 checkout 放在哪里都行。

## 快速开始


```bash
# 1. 环境识别（每次会话最先跑，10~15s）
python3 scripts/env_check.py --outdir ~/Downloads

# 2. 跨源探测（不下载任何字节）
python3 scripts/probe.py --query "Post Malone Psycho" --max 5

# 3. 下载第一个匹配候选
python3 scripts/netease.py --id <id> --label "Psycho" --outdir ~/Downloads
```

完整流程见 [SKILL.md](SKILL.md)。

## 各平台实测能力

**这张表是某一次环境的快照，不是常量。** 换网络、换时间、换机房都要重测。

| 平台 | 能力 | 说明 |
|---|---|---|
| **网易云** | 320k MP3 / FLAC | 优先走第三方解析器；解析器挂时自动降级到官方搜索 API + 官方直连（128k 完整曲目） |
| **QQ 音乐** | 128k MP3 | 仅免费曲；热门曲多为 VIP（`result=104003`），该曲走不通时转下一源 |
| **B 站** | 66k~322k MP3 | 必须走 DASH 独立音轨（`fnval=16`）；muxed mp4 只有 64k |
| **YouTube** | 视音频轨 | 需代理 + 浏览器 cookies；大陆直连通常 TLS 被墙 |

## 特性

- **零 pip 依赖**：全部脚本只用 Python 3.8+ 标准库；`ffmpeg`/`ffprobe` 用于转码与校验
- **跨平台**：不写死路径、不写死解释器名、不用 shell 专属语法（`ENV|pycmd` / `ENV|skilldir` / `ENV|outdir` 三行环境事实驱动）
- **诚实报告**：源码率与转码码率分开报；下载完不等于交付成功（通道体积上限因环境而异，需现场测）
- **不并发**：同一音源的请求一个一个来（实测并发会让上游解析器更快 503）
- **网络判定分层**：TLS 握手成功 != 可用，HTTP 4xx/5xx != 被墙 —— env_check.py /
  netcheck.py 分四层给出结论，而不是笼统的「能连上」
- **分卷自带零配置合并器**：合并-X.zip.py 放在分卷旁边直接跑，自己找分卷、
  按数字排序、校验字节数与 MD5、默认拒绝覆盖
- **受限曲目如实拒绝**：平台对匿名用户限权的曲目直接报「不可得」，
  不会下 30 秒试听再当成整首交付
- **版本标记会认**：默认排除 `DJ`/`live`/`翻唱`/`伴奏`/`remix` 等非原版候选，
  但**用户点名了某个版本时该版本优先**（"九万字 DJ" → 选 DJ 版，不是原版）

## 使用边界与免责声明

> **请先读这一节。**
>
> 本项目仅供**个人学习、技术研究与已获授权内容**的下载使用，**不用于商业用途**。
>
> - 本项目**不含任何 DRM 规避 / 解密代码**，不含任何密钥生成工具，不含任何第三方平台的凭据。
>   它调用的都是各平台**公开、免登录**的接口。
> - **音乐著作权归各自权利人所有。** 本项目不托管、不存储任何音乐文件。
> - 使用者需自行确保符合**适用法律法规**与各平台服务条款；
>   作者不承担任何法律责任、损害或赔偿责任。
> - 请**通过官方渠道支持艺人**（购买正版、平台离线缓存）。
> - 本项目遇到平台明确限定版权的曲目时**会主动拒绝并如实报告**，
>   不会绕过平台的内容授权判定。
>
> 若你是权利人并认为自己的权益受到侵害，请通过 GitHub 仓库的 Issue 或
> 对应平台的版权联系渠道反馈。

## 目录结构

```
SKILL.md                    主流程（Agent 读这个）
references/environment.md   跨 agent / 跨 OS 部署与执行手册
references/network.md       网络环境详解：被墙的四种表现、代理配置
references/edge-cases.md    边界情况手册：换源决策、版本错配、GUI 兜底
scripts/env_check.py        阶段 0 环境识别
scripts/probe.py            跨源探测（只读不下载）
scripts/netease.py          网易云（含三级降级链）
scripts/qq.py               QQ 免费曲
scripts/bilibili.py         B 站 DASH 音轨
scripts/youtube.py          YouTube（带网络降级链）
scripts/netcheck.py         按需网络诊断
scripts/convert_mp3.py      mp4 → mp3 批转
scripts/split_pack.py       大包切分卷 + Python/Windows/macOS-Linux 合并脚本
scripts/merge_parts.py      零配置合并器（分卷旁边直接跑）
scripts/dl_common.py        共享库（HTTP / 代理 / ffprobe / 路径）
tests/test_media_download.py  离线回归测试（python3 -m unittest discover -s tests）
```

## 测试

```bash
python3 -m unittest discover -s tests
```

全部离线，不联网、不下载。

## License

[MIT](LICENSE)

本项目不提供任何 warranty。若因使用本项目下载的内容引发纠纷，责任由使用者自行承担。