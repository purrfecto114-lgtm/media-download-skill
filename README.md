# media-download

> A multi-source audio/video download skill for AI agents: **probe first, then
> pick a source, then download, then verify every file.**
> Windows / macOS / Linux, Python 3.8+ standard library only (no pip dependencies).

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![tests](https://github.com/purrfecto114-lgtm/media-download-skill/actions/workflows/tests.yml/badge.svg)](https://github.com/purrfecto114-lgtm/media-download-skill/actions/workflows/tests.yml)

[中文文档](README.zh-CN.md)

## What this skill solves

Instead of calling one download endpoint and hoping for the best, the agent
**routes between several sources** and keeps its own claims honest:

- **Probe first** — NetEase / QQ Music / Bilibili / YouTube are queried for
  candidates without downloading a single byte of audio.
- **Pick a source** — a candidate must pass three checks: the artist matches,
  the duration is within 2s of the official length, and the title is not an
  instrumental / cover / key-change / live take.
- **Download with resume** — HTTP Range continuation, because a dropped
  connection mid-transfer is normal, not an exception.
- **Verify every file** — `ffprobe` checks duration, channels and size; the
  reported bitrate is the **source** bitrate, never the transcoded one.

## Install

Copy the skill directory into your agent runtime's skills folder:

```bash
# Claude Code / MCode / Cursor / Codex and similar runtimes
git clone https://github.com/purrfecto114-lgtm/media-download-skill.git \
    ~/.claude/skills/media-download
```

The skill root is the directory that contains `SKILL.md`. Every script resolves
its own paths from there, so the checkout can live anywhere.

## Quick start

```bash
# 1. Identify the runtime (run once per session, ~10-15s)
python3 scripts/env_check.py --outdir ~/Downloads

# 2. Probe across sources (downloads nothing)
python3 scripts/probe.py --query "Post Malone Psycho" --max 5

# 3. Download the first candidate that passes the checks
python3 scripts/netease.py --id <id> --label "Psycho" --outdir ~/Downloads
```

The full flow lives in [SKILL.md](SKILL.md) — that is the document your agent
reads.

## Platform capabilities

**This table is a snapshot of one environment, not a constant.** Re-measure
after a network change, a new machine or a new datacentre.

| Platform | Capability | Notes |
|---|---|---|
| **NetEase** | 320k MP3 / FLAC | Third-party resolver first; when it is down it falls back to the official search API + official direct link (128k, full track) |
| **QQ Music** | 128k MP3 | Free tracks only; most popular tracks are VIP (`result=104003`) and are reported, not retried |
| **Bilibili** | 66k~322k MP3 | Must use the standalone DASH audio track (`fnval=16`); a muxed mp4 carries only 64k |
| **YouTube** | audio or video | Needs a proxy plus browser cookies; a direct connection from mainland China is usually blocked at the TLS handshake |

## Features

- **No pip dependencies** — every script is Python 3.8+ standard library only.
  `ffmpeg` / `ffprobe` are needed for transcoding and verification.
- **Cross-platform** — no hardcoded paths, no hardcoded interpreter name, no
  shell-specific syntax. Three environment facts (`ENV|pycmd`, `ENV|skilldir`,
  `ENV|outdir`) drive everything.
- **Layered network verdicts** — a successful TLS handshake does not mean
  "reachable", and an HTTP 403 does not mean "blocked". `env_check.py` and
  `netcheck.py` separate DNS / TCP / TLS / HTTP and tell you which layer
  failed.
- **Honest reporting** — source bitrate and transcoded bitrate are reported
  separately; "downloaded" is not the same as "delivered", because the
  delivery size limit is environment-specific and must be measured on the spot.
- **No concurrency against one source** — requests to the same upstream are
  issued one at a time (measured: concurrent calls make the resolver fail
  with 503 much sooner).
- **Version markers are understood** — instrumental / live / cover / DJ /
  remix candidates are excluded by default, but a version the user explicitly
  asks for wins ("九万字 DJ" selects the DJ recording, not the studio one).
- **VIP tracks are refused, not bypassed** — when a track is restricted for
  anonymous clients, the skill reports that instead of downloading a 30-second
  preview and calling it a success.
- **Zero-configuration joiner for split archives** — `合并-X.zip.py` sits next
  to the parts and runs as-is: it finds the parts, orders them by number,
  verifies the byte count, prints the MD5 and refuses to overwrite.

## The scripts

| Script | Purpose |
|---|---|
| `env_check.py` | Stage 0: identify the runtime, the tools and the network |
| `probe.py` | Cross-source candidate lookup, downloads nothing |
| `netease.py` | NetEase MP3 / FLAC with a three-step fallback chain |
| `qq.py` | QQ Music, free tracks only |
| `bilibili.py` | Bilibili DASH audio (`--audio`) or muxed MP4 (`--video`), `--page` for multi-P videos |
| `youtube.py` | YouTube with a network-aware fallback chain |
| `netcheck.py` | On-demand four-layer network diagnosis |
| `convert_mp3.py` | Batch mp4 to mp3 |
| `split_pack.py` | Split a large payload into delivery-sized parts + join scripts |
| `merge_parts.py` | The zero-configuration joiner copied next to the parts |
| `dl_common.py` | Shared library (HTTP, proxies, ffprobe, paths) |

## Tests

```bash
python3 -m unittest discover -s tests
```

Fully offline — the suite never touches the network and never downloads
anything. CI runs it on Linux, macOS and Windows against Python 3.8, 3.11
and 3.12.

## Usage boundary and disclaimer

> **Please read this section first.**
>
> This project is for **personal study, technical research and content you are
> authorised to download**. It is **not for commercial use**.
>
> - It contains **no DRM circumvention or decryption code**, no key-generation
>   tooling and no third-party credentials. It calls only the **public,
>   login-free** endpoints of the platforms it supports.
> - **Music copyright belongs to its respective rights holders.** This project
>   hosts and stores no music files.
> - You are responsible for complying with applicable law and each platform's
>   terms of service; the author accepts no liability or damages.
> - Please **support the artists through official channels** (buy the release,
>   use the platform's offline cache).
> - When a platform explicitly restricts a track, this project **refuses and
>   reports it honestly**. It does not circumvent the platform's content
>   authorisation decision.
>
> If you are a rights holder and believe your rights have been infringed,
> please report it through an Issue on this repository or through the
> platform's own copyright contact channel.

## Repository layout

```
SKILL.md                    the main flow (this is what the agent reads)
references/environment.md   cross-agent, cross-OS deployment and execution guide
references/network.md       network behaviour: the four kinds of blocking, proxies
references/edge-cases.md    source switching, version mismatches, GUI fallback
scripts/env_check.py        stage 0: environment identification
scripts/probe.py            cross-source probing (read only)
scripts/netease.py          NetEase, with a three-step fallback chain
scripts/qq.py               QQ Music, free tracks
scripts/bilibili.py         Bilibili DASH audio
scripts/youtube.py          YouTube, with a network fallback chain
scripts/netcheck.py         on-demand network diagnosis
scripts/convert_mp3.py      batch mp4 to mp3
scripts/split_pack.py       split into parts + Python/Windows/macOS-Linux joiners
scripts/merge_parts.py      the zero-configuration joiner
scripts/dl_common.py        shared library (HTTP / proxy / ffprobe / paths)
tests/test_media_download.py  offline regression suite
```

## License

[MIT](LICENSE)

No warranty is provided. If a dispute arises from content downloaded with this
project, responsibility lies with the user.
