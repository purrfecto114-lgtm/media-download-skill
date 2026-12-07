"""
probe.py -- answer "which source has this song, and at what quality?"
WITHOUT downloading any audio.

Why probe first:
    The same title on different platforms is often a different master, a cover,
    a remix, or a VIP-only entry. The first search hit is frequently a cover
    (measured: searching NetEase for "Psycho" returns Russ's "Psycho, Pt. 2"
    and Red Velvet's "Psycho" before Post Malone's). Downloading first and
    checking later wastes minutes and produces files that get thrown away.

Output:
    NETEASE|<id>|<name>|<artist>|<durationSec>|<bestBr>
    QQ|<mid>|<name>|<singer>|<durationSec>|<free 0/1>|<vkeyResult>
    BILI|<bv>|<title>|<duration>
    SUMMARY|netease=N|qq=N|bili=N

Usage:
    python3 probe.py --query "Post Malone Psycho"
    python3 probe.py --query "Post Malone Psycho" --max 5 --flac
"""

import argparse
import json
import os
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dl_common import (  # noqa: E402
    emit,
    http_get,
    http_json,
)

RESOLVER = "https://music-api.gdstudio.xyz/api.php"
RESOLVER_HOME = "https://music.gdstudio.xyz/"
QQ_HOME = "https://y.qq.com/"
GUID = "10000"


def resolver_get(url, retries=2):
    """Resolver GET with backoff on 5xx.

    Measured 2026-12-05: the GD Studio resolver intermittently answers
    types=url with nginx 503 while types=search still works. A fixed short
    retry makes a transient outage look like "br=0 / no such track".
    """
    delay = 5.0
    for attempt in range(retries + 1):
        raw = http_json(url, headers={"Referer": RESOLVER_HOME}, retries=0)
        if raw is not None:
            return raw
        if attempt < retries:
            emit("INFO|resolver_retry|attempt=%d|sleep=%.0fs" % (attempt + 1, delay))
            time.sleep(delay)
            delay *= 2
    return None


def probe_netease(query, count, want_flac):
    out = []
    url = ("%s?types=search&source=netease&name=%s&count=%d&pages=1"
           % (RESOLVER, urllib.parse.quote(query), count))
    data = resolver_get(url)
    if not isinstance(data, list):
        # Resolver down -> use NetEase's own search API (measured 2026-12-06:
        # gdstudio 503s on everything while /api/cloudsearch/pc still serves
        # full metadata). No br probe is possible on that path -- the API
        # does not report the source bitrate -- so br stays 0 and the caller
        # must read that as "unknown", NOT as "no 320k available".
        rows = netease_official_search(query, count)
        for cand in rows:
            # br=0 here means UNKNOWN (the official API does not report a
            # source bitrate), NOT "no 320k available". Do not read it as
            # a quality verdict.
            out.append({
                "id": cand["id"],
                "name": cand["name"],
                "artist": cand["artist"],
                "duration": round(cand["duration_ms"] / 1000.0, 1),
                "br": 0,
            })
        return out

    ids = ",".join(str(c.get("id")) for c in data if c.get("id"))
    durations = {}
    if ids:
        detail = http_json("https://music.163.com/api/song/detail?ids=[%s]" % ids,
                           headers={"Referer": "https://music.163.com/"})
        if detail and detail.get("code") == 200:
            for song in detail.get("songs") or []:
                durations[str(song.get("id"))] = round(
                    float(song.get("duration") or 0) / 1000.0, 1)

    want_br = 999 if want_flac else 320
    for cand in data:
        song_id = str(cand.get("id"))
        br = 0
        res = resolver_get("%s?types=url&source=netease&id=%s&br=%d"
                           % (RESOLVER, song_id, want_br))
        if res:
            br = int(res.get("br") or 0)
        out.append({
            "id": song_id,
            "name": cand.get("name", ""),
            "artist": "/".join(cand.get("artist") or []),
            "duration": durations.get(song_id, 0),
            "br": br,
        })
    return out


def qq_vkey(mid):
    payload = {
        "req": {
            "module": "CDN.SrfCdnDispatchServer",
            "method": "GetCdnDispatch",
            "param": {"guid": GUID, "calltype": 0, "userip": ""},
        },
        "req_0": {
            "module": "vkey.GetVkeyServer",
            "method": "CgiGetVkey",
            "param": {
                "guid": GUID, "songmid": [mid], "songtype": [0], "uin": "0",
                "loginflag": 1, "platform": "20",
                "filename": ["M500%s.mp3" % mid],
            },
        },
        "comm": {"uin": 0, "format": "json", "ct": 24, "cv": 0},
    }
    enc = urllib.parse.quote(json.dumps(payload, separators=(",", ":")))
    data = http_json("https://u.y.qq.com/cgi-bin/musicu.fcg?format=json&data=" + enc,
                     headers={"Referer": QQ_HOME}, retries=1)
    if not data:
        return 0, 0
    try:
        info = data["req_0"]["data"]["midurlinfo"][0]
        result = int(info.get("result") or 0)
        free = 0 if not info.get("purl") else 1
        return result, free
    except Exception:
        return 0, 0


def netease_official_search(query, count, attempts=4, gap=9.0):
    """NetEase's own cloudsearch API -- fallback when the resolver is down.

    Measured 2026-12-06: /api/cloudsearch/pc works while gdstudio 503s, but
    it is aggressively rate-limited. A burst of requests returns
    {"code":-462} (a risk-control page, NOT data) -- and because that body
    is valid JSON, http_json() does NOT raise. The verdict must come from
    the `code` field and a non-empty result.songs.
    """
    url = ("https://music.163.com/api/cloudsearch/pc?s=%s&type=1&limit=%d"
           % (urllib.parse.quote(query), count))
    for attempt in range(attempts):
        raw = http_get(url, headers={"Referer": "https://music.163.com/"},
                       retries=0)
        if raw:
            try:
                data = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                data = None
            songs = (((data or {}).get("result") or {}).get("songs")) or []
            if songs:
                rows = []
                for s in songs:
                    rows.append({
                        "id": str(s.get("id")),
                        "name": s.get("name") or "",
                        "artist": "/".join(a.get("name") or ""
                                            for a in (s.get("ar") or [])),
                        "duration_ms": s.get("dt") or 0,
                        "fee": s.get("fee"),
                    })
                return rows
            emit("INFO|official_search_retry|attempt=%d|rate_limited" % (attempt + 1))
        else:
            emit("INFO|official_search_retry|attempt=%d|fetch_failed" % (attempt + 1))
        if attempt < attempts - 1:
            time.sleep(gap)
    return []


def probe_qq(query, count):
    out = []
    url = ("https://c.y.qq.com/soso/fcgi-bin/client_search_cp"
           "?format=json&p=1&n=%d&w=%s&cr=1&new_json=1"
           % (count, urllib.parse.quote(query)))
    data = http_json(url, headers={"Referer": QQ_HOME}, retries=2)
    if not data or data.get("code") != 0:
        return out
    songs = ((data.get("data") or {}).get("song") or {}).get("list") or []
    for song in songs:
        mid = str(song.get("mid") or "")
        result, free = qq_vkey(mid)
        out.append({
            "mid": mid,
            "name": song.get("name", ""),
            "singer": "/".join(s.get("name", "") for s in (song.get("singer") or [])),
            "duration": song.get("interval", 0),
            "free": free,
            "result": result,
        })
    return out


def probe_bili(query, count):
    import re
    from dl_common import bili_headers, http_get
    url = "https://search.bilibili.com/all?keyword=" + urllib.parse.quote(query)
    raw = http_get(url, headers=bili_headers(), timeout=25)
    if not raw:
        return []
    html = raw.decode("utf-8", "ignore")
    out = []
    seen = set()
    for card in html.split('class="bili-video-card"')[1:]:
        m = re.search(r"(BV[0-9A-Za-z]{10})", card)
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        title = re.search(r'title="([^"]*)"', card)
        dur = re.search(r'stats__duration[^>]*>([\d:]+)</', card)
        out.append({
            "bv": m.group(1),
            "title": (title.group(1) if title else ""),
            "duration": dur.group(1) if dur else "",
        })
        if len(out) >= count:
            break
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--query", required=True)
    ap.add_argument("--max", type=int, default=5)
    ap.add_argument("--flac", action="store_true")
    ap.add_argument("--sources", default="netease,qq,bili",
                    help="comma list: netease,qq,bili")
    args = ap.parse_args()

    wanted = [s.strip() for s in args.sources.split(",") if s.strip()]

    ne_count = qq_count = bili_count = 0

    if "netease" in wanted:
        for row in probe_netease(args.query, args.max, args.flac):
            # br="0" means the bitrate is UNKNOWN (official-API path). A real
            # "0" from the resolver would mean "no stream". Use "?" to tell
            # them apart on the wire.
            br = str(row["br"]) if row["br"] else "?"
            emit("NETEASE|%s|%s|%s|%s|%s" % (row["id"], row["name"], row["artist"],
                                             row["duration"], br))
            ne_count += 1

    if "qq" in wanted:
        for row in probe_qq(args.query, args.max):
            emit("QQ|%s|%s|%s|%s|%s|%s" % (row["mid"], row["name"], row["singer"],
                                           row["duration"], row["free"], row["result"]))
            qq_count += 1

    if "bili" in wanted:
        for row in probe_bili(args.query, args.max):
            emit("BILI|%s|%s|%s" % (row["bv"], row["title"], row["duration"]))
            bili_count += 1

    if ne_count == 0 and qq_count == 0 and bili_count == 0:
        emit("INFO|no candidates found")
    emit("SUMMARY|netease=%d|qq=%d|bili=%d" % (ne_count, qq_count, bili_count))


if __name__ == "__main__":
    main()
