"""
qq.py -- fetch a QQ Music track as MP3 without login.

Measured behaviour (2026-11):
    * Search:  c.y.qq.com/soso/fcgi-bin/client_search_cp -> mid, singer, interval
    * vkey:    u.y.qq.com/cgi-bin/musicu.fcg with guid=10000
    * Free tracks return a playable purl at 128 kbps (M500 mp3) or 96 kbps
      AAC (C400 m4a). VIP/paid tracks return result=104003 and NO purl at all.
      M800 (320k) and F000 (flac) are refused for anonymous clients.

    So QQ is a quality-ceiling-128k source and only for free tracks. When a
    track is VIP, this reports FAIL and the caller should fall through to
    YouTube / Bilibili instead of retrying.

    The GUID MATTERS. guid=10000 yields a purl; any other value yields an
    empty purl for the same song. Do not "randomize" it.

Output:
    OK|mid|label|128k|dstMB|durationSec|mp3
    SKIP|mid|label|exists
    FAIL|mid|label|reason
    PICK|mid|name|singer
    SUMMARY|ok=N|skip=N|fail=N

Usage:
    python3 qq.py --query "Moshi Moshi"
    python3 qq.py --mid 003hWm6O1QSJIK --label "Moshi Moshi"
    python3 qq.py --manifest list.txt
"""

import argparse
import json
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dl_common import (  # noqa: E402
    emit,
    ensure_dir,
    ffprobe_duration,
    first_matching_candidate,
    http_json,
    http_stream_to_file,
    requested_markers,
    resolve_download_dir,
    safe_filename,
)

GUID = "10000"
QQ_HOME = "https://y.qq.com/"


def search_qq(query, count=5):
    url = ("https://c.y.qq.com/soso/fcgi-bin/client_search_cp"
           "?format=json&p=1&n=%d&w=%s&cr=1&new_json=1"
           % (count, urllib.parse.quote(query)))
    data = http_json(url, headers={"Referer": QQ_HOME})
    if not data or data.get("code") != 0:
        return []
    return ((data.get("data") or {}).get("song") or {}).get("list") or []


def get_vkey(song_mid):
    """Ask for the 128k MP3 explicitly. Asking for M800/F000 gets 104003."""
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
                "guid": GUID,
                "songmid": [song_mid],
                "songtype": [0],
                "uin": "0",
                "loginflag": 1,
                "platform": "20",
                "filename": ["M500%s.mp3" % song_mid],
            },
        },
        "comm": {"uin": 0, "format": "json", "ct": 24, "cv": 0},
    }
    enc = urllib.parse.quote(json.dumps(payload, separators=(",", ":")))
    data = http_json("https://u.y.qq.com/cgi-bin/musicu.fcg?format=json&data=" + enc,
                     headers={"Referer": QQ_HOME})
    if not data:
        return None
    try:
        info = data["req_0"]["data"]["midurlinfo"][0]
        return {
            "result": int(info.get("result") or 0),
            "purl": info.get("purl") or "",
            "sip": (data["req"]["data"]["sip"] or [""])[0],
            "filename": info.get("filename") or "",
        }
    except Exception:
        return None


def load_manifest(path):
    items = []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            parts = text.split("|")
            head = parts[0].strip()
            label = parts[1].strip() if len(parts) > 1 else ""
            if head and len(head) == 14 and head.isalnum():
                items.append({"mid": head, "query": "", "label": label})
            else:
                items.append({"mid": "", "query": head, "label": label})
    return items


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--query", default="")
    ap.add_argument("--mid", default="")
    ap.add_argument("--expect-artist", default="",
                    help="only accept candidates whose singer matches this")
    ap.add_argument("--manifest", default="")
    ap.add_argument("--outdir", default="")
    ap.add_argument("--label", default="")
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args()

    outdir = args.outdir or resolve_download_dir()
    if not outdir or not os.path.isdir(outdir):
        emit("FAIL|-|-|could not resolve download dir; pass --outdir")
        emit("SUMMARY|ok=0|skip=0|fail=1")
        sys.exit(1)
    ensure_dir(outdir)

    items = []
    if args.mid:
        items.append({"mid": args.mid, "query": "", "label": args.label})
    if args.query:
        items.append({"mid": "", "query": args.query, "label": args.label})
    if args.manifest:
        if not os.path.isfile(args.manifest):
            emit("FAIL|-|-|manifest not found")
            emit("SUMMARY|ok=0|skip=0|fail=1")
            sys.exit(1)
        items.extend(load_manifest(args.manifest))
    if not items:
        emit("FAIL|-|-|nothing to do (pass --query/--mid/--manifest)")
        emit("SUMMARY|ok=0|skip=0|fail=1")
        sys.exit(1)

    ok = skip = fail = 0

    for item in items:
        mid = item["mid"]
        name = safe_filename(item["label"])
        src_dur = 0.0

        if not mid:
            candidates = search_qq(item["query"], 5)
            if not candidates:
                emit("FAIL|-|%s|search returned nothing" % item["query"])
                fail += 1
                continue
            # First candidate that passes the identity check -- do not keep
            # collecting candidates to compare bitrates.
            hit, skipped = first_matching_candidate(
                candidates, expect_artist=args.expect_artist,
                title_key="name", artist_key="singer",
                allow=requested_markers(item["query"]))
            for cand, reason in skipped:
                emit("SKIP_CAND|%s|%s|%s" % (cand.get("mid"), cand.get("name"), reason))
            if not hit:
                emit("FAIL|-|%s|no candidate passed the identity check" % item["query"])
                fail += 1
                continue
            mid = str(hit.get("mid") or "")
            src_dur = float(hit.get("interval") or 0)
            if not name:
                name = safe_filename(str(hit.get("name") or ""))
            singers = "/".join(s.get("name", "") for s in (hit.get("singer") or []))
            emit("PICK|%s|%s|%s" % (mid, hit.get("name"), singers))

        if not name:
            name = mid

        dst = os.path.join(outdir, name + ".mp3")
        if os.path.isfile(dst) and not args.overwrite:
            emit("SKIP|%s|%s|exists (use --overwrite)" % (mid, name))
            skip += 1
            continue

        vkey = get_vkey(mid)
        if not vkey:
            emit("FAIL|%s|%s|vkey request failed" % (mid, name))
            fail += 1
            continue
        if vkey["result"] == 104003 or not vkey["purl"]:
            emit("FAIL|%s|%s|qq_no_url|result=%d|vip_or_paid" % (mid, name, vkey["result"]))
            fail += 1
            continue

        url = vkey["sip"] + vkey["purl"]
        got, err = http_stream_to_file(url, dst, timeout=300, referer=QQ_HOME)
        if not got:
            emit("FAIL|%s|%s|download failed (%s)" % (mid, name, err))
            fail += 1
            continue
        if got < 1024:
            emit("FAIL|%s|%s|downloaded file too small" % (mid, name))
            fail += 1
            continue

        dur = ffprobe_duration(dst)
        if src_dur > 0 and dur > 0 and abs(dur - src_dur) > 2.0:
            emit("FAIL|%s|%s|duration mismatch got=%.1fs want=%.1fs"
                 % (mid, name, dur, src_dur))
            fail += 1
            continue

        size = os.path.getsize(dst)
        emit("OK|%s|%s|128k|%.2fMB|%.1fs|mp3" % (mid, name, size / 1048576.0, dur))
        ok += 1

    emit("SUMMARY|ok=%d|skip=%d|fail=%d" % (ok, skip, fail))
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    main()
