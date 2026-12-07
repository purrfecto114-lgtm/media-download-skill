"""
netcheck.py -- diagnose whether this machine can reach the download sources.

Run this ON DEMAND, right before the source that needs it -- not as a blanket
pre-flight. On a mainland-China connection the failure mode is not "connection
refused" and not "timeout": it is TCP connect succeeds, then the TLS handshake
is reset. A naive script reports that as a generic error and the agent then
burns time retrying. This script separates the layers and prints what each
layer actually did.

Usage:
    python3 netcheck.py --only netease      # NetEase API + CDN only
    python3 netcheck.py --only bilibili     # Bilibili API + CDN only
    python3 netcheck.py --only qq           # QQ API + CDN only
    python3 netcheck.py --only youtube      # YouTube + googlevideo
    python3 netcheck.py --only pip --only github
    python3 netcheck.py --all               # every source (full diagnostic)
    python3 netcheck.py --all --proxy       # every source + proxy validation
    python3 netcheck.py --json              # machine-readable

Cost control (the point of the lazy design):
    * `--only <group>` probes only that group's hosts, not all ten.
    * Proxy enumeration + CONNECT validation only runs when the YouTube group
      is in scope, or when --proxy is passed explicitly. Every other source is
      reachable directly from mainland China, so proxy probing is dead weight
      for them -- and it is the expensive part (a CONNECT round trip plus a
      live TLS GET per candidate).

Output (one line per source):
    NET|<source>|<verdict>|<detail>|<extra>
    PROXY|<url>|<source>|<works_for_youtube>
    SUMMARY|ok=N|blocked=N|unknown=N
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dl_common import (  # noqa: E402
    discover_proxies,
    emit,
    find_ytdlp,
    http_reachable,
    local_proxy_candidates,
    port_open,
    proxy_is_http_proxy,
    proxy_works,
    redact_proxy_url,
    tls_probe,
)

# name -> (hostname, port, probe_path, why-we-care)
SOURCES = {
    "youtube": ("www.youtube.com", 443, "/", "audio/video source, needs a working path"),
    "googlevideo": ("redirector.googlevideo.com", 443, "/", "CDN that actually serves media"),
    "netease": ("music-api.gdstudio.xyz", 443, "/api.php?types=search&source=netease&name=x&count=1",
                "NetEase resolver (GD Studio)"),
    "netease_cdn": ("m701.music.126.net", 443, "/", "NetEase media CDN"),
    "qq": ("c.y.qq.com", 443,
           "/soso/fcgi-bin/client_search_cp?format=json&p=1&n=1&w=x&cr=1&new_json=1",
           "QQ Music search + vkey API"),
    "qq_cdn": ("sjy.stream.qqmusic.qq.com", 443, "/", "QQ Music media CDN"),
    "bilibili": ("api.bilibili.com", 443, "/x/web-interface/view?bvid=BV1gYNd6dELi",
                 "Bilibili view/playurl API"),
    "bilibili_cdn": ("upos-sz-estghw.bilivideo.com", 443, "/", "Bilibili media CDN"),
    "pip": ("pypi.org", 443, "/simple/yt-dlp/", "installing yt-dlp"),
    "github": ("github.com", 443, "/", "yt-dlp binary fallback"),
}

# Friendly group names -> the hosts that group actually needs.
GROUPS = {
    "netease": ["netease", "netease_cdn"],
    "qq": ["qq", "qq_cdn"],
    "bilibili": ["bilibili", "bilibili_cdn"],
    "youtube": ["youtube", "googlevideo"],
    "pip": ["pip"],
    "github": ["github"],
}


def resolve_sources(only):
    """Expand group aliases / source names. Returns (names, unknown_name)."""
    names = []
    for item in only:
        key = (item or "").strip().lower()
        if key in GROUPS:
            names.extend(GROUPS[key])
        elif key in SOURCES:
            names.append(key)
        else:
            return None, key
    seen = set()
    ordered = []
    for n in names:
        if n not in seen:
            seen.add(n)
            ordered.append(n)
    return ordered, ""


def check_direct(sources, timeout):
    """Four-layer verdict per source: DNS -> TCP -> TLS -> real HTTP."""
    out = {}
    for name in sources:
        host, port, path, _ = SOURCES[name]
        res = tls_probe(host, port, timeout=timeout)
        if res["verdict"] == "ok":
            ok, detail = http_reachable("https://%s%s" % (host, path), timeout=timeout)
            res["http"] = ok
            res["http_detail"] = detail
            if not ok:
                res["verdict"] = "http_blocked"
            else:
                res["detail"] = "http %s" % detail
        else:
            res["http"] = False
            res["http_detail"] = ""
        out[name] = res
    return out


def check_proxies(sources):
    """Test every plausible proxy against the sources that matter.

    Two gates: the port must actually speak HTTP CONNECT, and a real TLS GET
    through it must succeed. An open port alone is not a proxy.
    """
    candidates = []

    for url, src in discover_proxies():
        candidates.append((url, src))

    for url, _scheme in local_proxy_candidates():
        hostport = url.split("//", 1)[1]
        host, _, port = hostport.partition(":")
        if port_open(host, int(port or 0)):
            candidates.append((url, "local:%s" % hostport))

    seen = set()
    results = []
    for url, src in candidates:
        if url in seen:
            continue
        seen.add(url)
        if not proxy_is_http_proxy(url):
            emit("PROXY|%s|%s|skipped=not_a_proxy" % (redact_proxy_url(url), src))
            continue
        works_yt = proxy_works(url, "www.youtube.com") if "youtube" in sources else False
        works_bili = proxy_works(url, "api.bilibili.com") if "bilibili" in sources else False
        safe_url = redact_proxy_url(url)
        results.append({"url": safe_url, "source": src, "youtube": works_yt,
                        "bilibili": works_bili})
        emit("PROXY|%s|%s|yt=%s|bili=%s" % (safe_url, src, int(works_yt), int(works_bili)))
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", action="append", default=[],
                    help="check this source or group (repeatable): netease|qq|bilibili|youtube|pip|github")
    ap.add_argument("--all", action="store_true",
                    help="check every source (this is also the default when no --only is given)")
    ap.add_argument("--proxy", action="store_true",
                    help="enumerate and validate proxies even if YouTube is not in scope")
    ap.add_argument("--no-proxy", action="store_true",
                    help="never enumerate proxies, even for YouTube")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--timeout", type=float, default=6.0)
    args = ap.parse_args()

    if args.only:
        names, unknown = resolve_sources(args.only)
        if unknown:
            emit("FAIL|-|unknown source or group: %s" % unknown)
            emit("SUMMARY|ok=0|blocked=0|unknown=0")
            sys.exit(1)
    else:
        names = list(SOURCES.keys())

    yt_in_scope = any(n in ("youtube", "googlevideo") for n in names)

    # Proxy enumeration is the expensive part (a CONNECT round trip plus a live
    # TLS GET per candidate) and only YouTube needs it. Skip it unless it can
    # actually change the outcome.
    if args.no_proxy:
        want_proxy = False
    elif args.proxy:
        want_proxy = True
    else:
        want_proxy = yt_in_scope

    direct = check_direct(names, args.timeout)
    proxies = check_proxies(names) if want_proxy else []

    ok = blocked = unknown_n = 0
    for name in names:
        res = direct[name]
        verdict = res["verdict"]
        if verdict == "ok":
            state = "ok"
            ok += 1
        elif verdict == "dns_fail":
            state = "dns_fail"
            unknown_n += 1
        else:
            state = verdict
            blocked += 1
        extra = ""
        if name in ("youtube", "googlevideo") and state != "ok":
            yt_proxy = next((p["url"] for p in proxies if p["youtube"]), "")
            extra = "use_proxy=%s" % (yt_proxy or "none")
        # When the HTTP layer is what failed, its own detail is the useful
        # text -- the TLS detail is empty by then, so the verdict used to
        # print "NET|netease|http_blocked||" with no reason at all.
        detail = res["detail"]
        if state == "http_blocked":
            detail = res.get("http_detail") or detail
        emit("NET|%s|%s|%s|%s" % (name, state, str(detail)[:90], extra))

    if yt_in_scope:
        ytdlp = find_ytdlp()
        emit("TOOL|yt-dlp|%s" % (" ".join(ytdlp) if ytdlp else "NOT INSTALLED"))

    if args.json:
        emit("JSON|%s" % json.dumps({"direct": direct, "proxies": proxies},
                                    ensure_ascii=False))

    emit("SUMMARY|ok=%d|blocked=%d|unknown=%d" % (ok, blocked, unknown_n))


if __name__ == "__main__":
    main()
