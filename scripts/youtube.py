"""
youtube.py -- download YouTube audio or video, with a network-aware fallback chain.

This script exists because YouTube is the one source whose availability
depends on the machine's network situation, not just on its API:

  * On a mainland-China connection, TLS to www.youtube.com is reset. DNS
    resolves and the TCP port connects, so a naive "can I reach it?" check
    says yes. The real failure only shows up at the TLS handshake.
  * Even with a proxy, YouTube's "Sign in to confirm you're not a bot"
    check can block anonymous clients. Cookies and alternate player clients
    are the escape hatches.
  * yt-dlp itself may not be installed.

So the script tries a ladder of strategies and reports which one worked:

  1. yt-dlp, direct
  2. yt-dlp, through each detected proxy
  3. yt-dlp with cookies explicitly supplied by the user (optional)
  4. yt-dlp with an alternate player client

Browser cookies are never discovered or read automatically. Use
--cookies-from-browser only when the user explicitly authorizes that access.

Output:
    OK|id|title|srcBitrate|dstMB|durationSec|format|strategy
    FAIL|id|title|reason
    INFO|... (diagnostics)
    SUMMARY|ok=N|fail=N

Usage:
    python3 youtube.py --url "https://www.youtube.com/watch?v=..."
    python3 youtube.py --url "..." --audio
    python3 youtube.py --url "..." --proxy http://127.0.0.1:7890
    python3 youtube.py --probe          # only test reachability, download nothing
"""

import argparse
import json
import os
import subprocess
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dl_common import (  # noqa: E402
    emit,
    ensure_dir,
    find_ytdlp,
    find_tool,
    http_reachable,
    local_proxy_candidates,
    port_open,
    proxy_works,
    redact_proxy_url,
    resolve_download_dir,
    safe_filename,
    tls_probe,
)

# Player clients to try when the default one trips the bot check.
# Order matters: 'default' is the standard client, the rest are fallbacks.
PLAYER_CLIENTS = ["default", "android", "ios", "tv", "web_safari"]


def parse_video_id(url):
    """Extract an 11-character ID only from trusted YouTube URL hosts."""
    import re

    if re.fullmatch(r"[A-Za-z0-9_-]{11}", url or ""):
        return url
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except (TypeError, ValueError):
        return ""

    allowed_hosts = {
        "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
        "youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com",
    }
    if (parsed.scheme.lower() != "https" or host not in allowed_hosts
            or parsed.username is not None or parsed.password is not None
            or port not in (None, 443)):
        return ""

    if host == "youtu.be":
        candidate = parsed.path.strip("/")
        if "/" in candidate:
            return ""
        return candidate if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate) else ""
    if parsed.path == "/watch":
        values = urllib.parse.parse_qs(parsed.query, keep_blank_values=True).get("v", [])
        if len(values) == 1 and re.fullmatch(r"[A-Za-z0-9_-]{11}", values[0]):
            return values[0]
        return ""
    match = re.fullmatch(r"/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{11})/?", parsed.path)
    return match.group(1) if match else ""


def build_download_attempts(candidates, cookies_from_browser=None):
    """Build fallback attempts without reading local browser data implicitly."""
    attempts = []
    for name, proxy in candidates:
        attempts.append((name, proxy, "default", cookies_from_browser or None))
        for client in PLAYER_CLIENTS[1:]:
            attempts.append((name, proxy, client, cookies_from_browser or None))
    return attempts

def build_candidates(explicit_proxy=None):
    """Ordered list of (strategy_name, proxy_url)."""
    candidates = []

    if explicit_proxy:
        candidates.append(("explicit-proxy", explicit_proxy))
        return candidates

    candidates.append(("direct", None))

    from dl_common import discover_proxies
    for url, src in discover_proxies():
        candidates.append(("proxy:%s" % src, url))

    for url, _scheme in local_proxy_candidates():
        hostport = url.split("//", 1)[1]
        host, _, port = hostport.partition(":")
        if port_open(host, int(port or 0)):
            candidates.append(("proxy:local:%s" % hostport, url))

    # de-duplicate by proxy url, keep first occurrence
    seen = set()
    unique = []
    for name, proxy in candidates:
        key = proxy or "direct"
        if key in seen:
            continue
        seen.add(key)
        unique.append((name, proxy))
    return unique


def run_ytdlp(ytdlp, url, outdir, audio, proxy=None, client="default",
              cookies_from_browser=None, cookies_file=None, timeout=600,
              dump_json=False):
    """Run yt-dlp once. Returns (ok, payload_dict_or_None, error_string)."""
    cmd = list(ytdlp)
    cmd += ["--no-warnings", "--no-playlist", "--socket-timeout", "20", "--retries", "2"]

    if proxy:
        cmd += ["--proxy", proxy]

    if audio:
        cmd += ["-f", "bestaudio/best", "-x", "--audio-format", "mp3",
                "--audio-quality", "0"]
    else:
        cmd += ["-f", "bestvideo+bestaudio/best"]

    if client and client != "default":
        cmd += ["--extractor-args", "youtube:player_client=%s" % client]
    elif client == "default":
        cmd += ["--extractor-args", "youtube:player_client=default"]

    if cookies_from_browser:
        cmd += ["--cookies-from-browser", cookies_from_browser]
    if cookies_file:
        cmd += ["--cookies", cookies_file]

    if dump_json:
        cmd += ["--dump-single-json", "--skip-download"]
    else:
        cmd += ["-o", os.path.join(outdir, "%(title).150B.%(ext)s")]

    cmd += [url]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, None, "timeout after %ds" % timeout
    except Exception as e:  # noqa: BLE001
        return False, None, "%s: %s" % (type(e).__name__, str(e)[:100])

    if dump_json:
        if proc.returncode != 0:
            return False, None, (proc.stderr or "").strip().splitlines()[-1][:200] \
                if (proc.stderr or "").strip() else "exit %d" % proc.returncode
        try:
            return True, json.loads(proc.stdout), ""
        except Exception as e:  # noqa: BLE001
            return False, None, "bad json: %s" % str(e)[:80]

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        last = err.splitlines()[-1][:220] if err else "exit %d" % proc.returncode
        return False, None, last
    return True, None, ""


def classify_error(msg):
    """Map a yt-dlp error to a short reason code."""
    text = (msg or "").lower()
    if "not a bot" in text or "sign in to confirm" in text:
        return "bot_check"
    if "tls" in text or "ssl" in text or "connection" in text or "timed out" in text \
            or "eof" in text or "reset" in text:
        return "network"
    if "private" in text:
        return "private"
    if "unavailable" in text or "removed" in text:
        return "unavailable"
    if "age" in text and "sign in" in text:
        return "age_restricted"
    if "geo" in text or "not available in your country" in text:
        return "geo_blocked"
    if "members-only" in text or "join this channel" in text:
        return "members_only"
    if "http error 429" in text or "too many requests" in text:
        return "rate_limited"
    if "unable to download" in text:
        return "network"
    if "403" in text:
        return "forbidden"
    return "error"


def probe(url, explicit_proxy=None):
    """Reachability test only. Never downloads a byte."""
    ytdlp = find_ytdlp()
    if not ytdlp:
        emit("INFO|yt-dlp not installed")
        emit("INFO|install with: pip install yt-dlp (use a mirror if pypi is blocked)")
        emit("SUMMARY|ok=0|fail=1")
        return 1

    direct = tls_probe("www.youtube.com", 443)
    emit("NET|direct|%s|%s" % (direct["verdict"], direct["detail"][:80]))
    if direct["verdict"] != "ok":
        http_ok, detail = http_reachable("https://www.youtube.com/")
        emit("NET|direct_http|%s|%s" % ("ok" if http_ok else "fail", detail))

    for name, proxy in build_candidates(explicit_proxy):
        if proxy and not proxy_works(proxy, "www.youtube.com"):
            emit("PROXY|%s|unreachable" % redact_proxy_url(proxy))
            continue
        ok, payload, err = run_ytdlp(ytdlp, url, os.getcwd(), True, proxy=proxy,
                                     dump_json=True, timeout=180)
        if ok and payload:
            emit("PROBE|OK|%s|%s|%ss" % (name, payload.get("title", "")[:60],
                                         payload.get("duration") or "?"))
            emit("SUMMARY|ok=1|fail=0")
            return 0
        emit("PROBE|FAIL|%s|%s|%s" % (name, classify_error(err), err[:160]))

    emit("SUMMARY|ok=0|fail=1")
    return 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="")
    ap.add_argument("--id", default="")
    ap.add_argument("--outdir", default="")
    ap.add_argument("--audio", action="store_true", default=True)
    ap.add_argument("--video", action="store_true")
    ap.add_argument("--proxy", default="")
    ap.add_argument("--cookies", default="", help="path to cookies.txt")
    ap.add_argument("--cookies-from-browser", default="",
                    help="explicitly authorize yt-dlp to read this browser's cookies; never automatic")
    ap.add_argument("--probe", action="store_true", help="test only, download nothing")
    ap.add_argument("--timeout", type=int, default=900)
    args = ap.parse_args()

    if args.video:
        args.audio = False

    url = args.url
    if not url and args.id:
        url = "https://www.youtube.com/watch?v=%s" % args.id
    if not url:
        emit("FAIL|-|-|need --url or --id")
        emit("SUMMARY|ok=0|fail=0")
        sys.exit(1)

    vid = parse_video_id(url)
    if not vid:
        emit("FAIL|-|-|cannot parse a video id from: %s" % url)
        emit("SUMMARY|ok=0|fail=0")
        sys.exit(1)

    if args.probe:
        sys.exit(probe(url, args.proxy or None))

    outdir = args.outdir or resolve_download_dir()
    if not outdir or not os.path.isdir(outdir):
        emit("FAIL|-|-|could not resolve download dir; pass --outdir")
        emit("SUMMARY|ok=0|fail=0")
        sys.exit(1)
    ensure_dir(outdir)

    ytdlp = find_ytdlp()
    if not ytdlp:
        emit("FAIL|-|-|yt-dlp not found; install: pip install yt-dlp")
        emit("SUMMARY|ok=0|fail=0")
        sys.exit(1)

    # Step 1: get metadata. This is cheap and tells us the title, duration and
    # whether the video is accessible at all, before we spend bandwidth.
    meta = None
    last_err = ""
    for name, proxy in build_candidates(args.proxy or None):
        if proxy and not proxy_works(proxy, "www.youtube.com"):
            emit("INFO|proxy %s cannot reach youtube, skipping" % redact_proxy_url(proxy))
            continue
        ok, payload, err = run_ytdlp(ytdlp, url, outdir, args.audio, proxy=proxy,
                                     cookies_from_browser=args.cookies_from_browser or None,
                                     cookies_file=args.cookies or None,
                                     dump_json=True, timeout=180)
        if ok and payload:
            meta = payload
            emit("INFO|metadata via %s|%s|%ss" % (name, payload.get("title", "")[:60],
                                                   payload.get("duration") or "?"))
            break
        last_err = err
        emit("INFO|metadata failed via %s|%s|%s" % (name, classify_error(err), err[:140]))

    if meta is None:
        reason = classify_error(last_err)
        emit("FAIL|%s|-|metadata unavailable (%s): %s" % (vid, reason, last_err[:200]))
        if reason == "network":
            emit("INFO|run netcheck.py to see whether a proxy is needed")
            emit("INFO|then retry with --proxy http://127.0.0.1:PORT")
        elif reason == "bot_check":
            emit("INFO|retry with --cookies-from-browser edge|chrome|firefox")
        emit("SUMMARY|ok=0|fail=1")
        sys.exit(1)

    title = safe_filename(str(meta.get("title") or vid))
    duration = float(meta.get("duration") or 0)
    # Report the SOURCE bitrate, not the transcoded output bitrate.
    src_br = 0
    for fmt in (meta.get("formats") or []):
        br = fmt.get("abr") or fmt.get("tbr") or 0
        if fmt.get("vcodec") == "none" and br:
            src_br = int(br)
            break

    # Step 2: download with the full ladder.
    attempts = build_download_attempts(
        build_candidates(args.proxy or None),
        cookies_from_browser=args.cookies_from_browser or None)

    seen = set()
    ok_count = 0
    for name, proxy, client, browser in attempts:
        key = (proxy, client, browser)
        if key in seen:
            continue
        seen.add(key)
        strategy = "%s|client=%s%s" % (
            name, client,
            "|cookies-from-browser=%s" % browser if browser else "")
        emit("TRY|%s" % strategy)
        ok, _payload, err = run_ytdlp(
            ytdlp, url, outdir, args.audio, proxy=proxy, client=client,
            cookies_from_browser=browser,
            cookies_file=args.cookies or None,
            timeout=args.timeout)
        if ok:
            produced = find_produced(outdir, title, args.audio)
            if not produced:
                emit("INFO|yt-dlp reported success but no file matched, retrying")
                continue
            path, size = produced
            fmt = "mp3" if args.audio else "mp4"
            emit("OK|%s|%s|%s|%.2fMB|%.1fs|%s|%s"
                 % (vid, title, ("%dk" % src_br) if src_br else "unknown",
                    size / 1048576.0, duration, fmt, strategy))
            ok_count = 1
            break
        emit("INFO|failed %s|%s|%s" % (strategy, classify_error(err), err[:140]))
        if classify_error(err) in ("private", "unavailable", "members_only",
                                   "age_restricted", "geo_blocked"):
            emit("FAIL|%s|%s|unavailable (%s)" % (vid, title, classify_error(err)))
            break
    if not ok_count:
        emit("FAIL|%s|%s|all strategies exhausted" % (vid, title))
    emit("SUMMARY|ok=%d|fail=%d" % (ok_count, 0 if ok_count else 1))
    sys.exit(0 if ok_count else 1)


def find_produced(outdir, title, audio):
    """Find the file yt-dlp just wrote. Returns (path, size) or None."""
    exts = (".mp3", ".m4a") if audio else (".mp4", ".mkv", ".webm")
    candidates = []
    for name in os.listdir(outdir):
        path = os.path.join(outdir, name)
        if not os.path.isfile(path):
            continue
        if not name.lower().endswith(exts):
            continue
        if audio and name.lower().endswith(".m4a"):
            # yt-dlp may leave the pre-extraction m4a next to the mp3
            if os.path.exists(os.path.splitext(path)[0] + ".mp3"):
                continue
        candidates.append(path)
    if not candidates:
        return None
    path = max(candidates, key=os.path.getmtime)
    return path, os.path.getsize(path)


if __name__ == "__main__":
    main()
