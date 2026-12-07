"""
bilibili.py -- download Bilibili videos (mp4) or audio-only tracks (mp3).

Two routes, both login-free:

  AUDIO  fnval=16  -> DASH standalone audio stream, up to ~322 kbps AAC.
                     This is the right route for "give me the MP3".
  VIDEO  fnval=0 + platform=html5&high_quality=1 -> a single muxed mp4.

Do NOT download the muxed mp4 and then extract audio: measured on 2026-11 the
html5 720P mp4 carries 186 kbps AAC, the html5 360P mp4 carries 64 kbps AAC.
The DASH audio stream of the same video is strictly better and smaller.

The one thing that is easy to get wrong: the API returns HTTP 412 with an
HTML error page when the request lacks a `buvid3` cookie. A User-Agent is NOT
enough. get_buvid3() handles this -- do not strip the cookie header.

Output:
    OK|bv|label|srcKbps|dstMB|durationSec|kind
    SKIP|bv|label|exists
    FAIL|bv|label|reason
    PICK|bv|title|durationSec
    SUMMARY|ok=N|skip=N|fail=N

Usage:
    python3 bilibili.py --bv BV1gYNd6dELi --label "song" --audio
    python3 bilibili.py --bv BV1gYNd6dELi --label "song" --video
    python3 bilibili.py --manifest list.txt --audio
    python3 bilibili.py --search "Dont Let Me Down Illenium"
"""

import argparse
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dl_common import (  # noqa: E402
    bili_headers,
    bili_json,
    candidate_identity_ok,
    emit,
    ensure_dir,
    ffmpeg_to_mp3,
    ffprobe_duration,
    http_get,
    http_json,
    http_stream_to_file,
    requested_markers,
    resolve_download_dir,
    safe_filename,
)

BILI_HOME = "https://www.bilibili.com/"
BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")


def api_get(url):
    return bili_json(url)


def get_view(bv):
    data = api_get("https://api.bilibili.com/x/web-interface/view?bvid=%s" % bv)
    if not data or data.get("code") != 0:
        code = data.get("code") if data else "null"
        msg = data.get("message") if data else "no response"
        return None, "api code %s: %s" % (code, msg)
    return data.get("data") or {}, ""


def search_bilibili(keyword, limit=5):
    """Parse the SSR'd search page. No browser, no API key."""
    import urllib.parse
    url = "https://search.bilibili.com/all?keyword=" + urllib.parse.quote(keyword)
    raw = http_get(url, headers=bili_headers(), timeout=25)
    if not raw:
        return []
    html = raw.decode("utf-8", "ignore")
    out = []
    seen = set()
    for card in html.split('class="bili-video-card"')[1:]:
        m = BV_RE.search(card)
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
        if len(out) >= limit:
            break
    return out


def playurl(bv, cid, fnval, extra=""):
    url = ("https://api.bilibili.com/x/player/playurl"
           "?bvid=%s&cid=%s&qn=64&fnval=%d&fnver=0&fourk=1%s" % (bv, cid, fnval, extra))
    return api_get(url)


def duration_to_seconds(text):
    if not text:
        return 0.0
    parts = str(text).split(":")
    try:
        total = 0.0
        for part in parts:
            total = total * 60 + float(part)
        return total
    except ValueError:
        return 0.0


def load_manifest(path):
    items = []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            parts = text.split("|")
            label = parts[1].strip() if len(parts) > 1 else ""
            m = BV_RE.search(parts[0])
            if not m:
                emit("FAIL|-|%s|no BV id in: %s" % (label, parts[0]))
                continue
            items.append({"bv": m.group(1), "label": label})
    return items


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bv", default="")
    ap.add_argument("--search", default="")
    ap.add_argument("--manifest", default="")
    ap.add_argument("--label", default="")
    ap.add_argument("--outdir", default="")
    ap.add_argument("--audio", action="store_true", help="DASH audio -> mp3")
    ap.add_argument("--video", action="store_true", help="muxed mp4")
    ap.add_argument("--bitrate", default="320k")
    ap.add_argument("--qn", type=int, default=64, help="requested quality (64=720P)")
    ap.add_argument("--page", type=int, default=1,
                    help="which part of a multi-P video to download (1-based)")
    ap.add_argument("--expect-artist", default="",
                    help="only accept candidates whose title mentions this artist")
    ap.add_argument("--overwrite", action="store_true")
    ap.add_argument("--keep-source", action="store_true")
    args = ap.parse_args()

    if not (args.audio or args.video):
        args.audio = True

    outdir = args.outdir or resolve_download_dir()
    if not outdir or not os.path.isdir(outdir):
        emit("FAIL|-|-|could not resolve download dir; pass --outdir")
        emit("SUMMARY|ok=0|skip=0|fail=1")
        sys.exit(1)
    ensure_dir(outdir)

    if args.search and not args.bv and not args.manifest:
        hits = search_bilibili(args.search, 8)
        if not hits:
            emit("FAIL|-|%s|search returned nothing" % args.search)
            emit("SUMMARY|ok=0|skip=0|fail=1")
            sys.exit(1)
        # First candidate that passes the identity check is the answer.
        # Everything after it is listed for reference only -- do not download
        # several candidates just to compare bitrates.
        chosen = None
        allow = requested_markers(args.search)
        for hit in hits:
            ok, reason = candidate_identity_ok(hit["title"], hit["title"],
                                              args.expect_artist or None, allow)
            if ok and chosen is None:
                chosen = hit
                emit("PICK|%s|%s|%s" % (hit["bv"], hit["title"], hit["duration"]))
            elif not ok:
                emit("SKIP_CAND|%s|%s|%s" % (hit["bv"], hit["title"], reason))
            else:
                emit("ALT|%s|%s|%s" % (hit["bv"], hit["title"], hit["duration"]))
        emit("SUMMARY|ok=0|skip=0|fail=0")
        sys.exit(0)

    items = []
    if args.bv:
        items.append({"bv": args.bv, "label": args.label})
    if args.manifest:
        if not os.path.isfile(args.manifest):
            emit("FAIL|-|-|manifest not found")
            emit("SUMMARY|ok=0|skip=0|fail=1")
            sys.exit(1)
        items.extend(load_manifest(args.manifest))
    if not items:
        emit("FAIL|-|-|nothing to do (pass --bv/--manifest/--search)")
        emit("SUMMARY|ok=0|skip=0|fail=1")
        sys.exit(1)

    ok = skip = fail = 0
    # Stage INSIDE outdir on purpose: a system temp dir (/tmp) is usually a
    # different filesystem, and os.replace() across filesystems raises
    # EXDEV ("Invalid cross-device link") -- the download is lost at the
    # very last step. netease.py already stages inside outdir for exactly
    # this reason; bilibili.py did not, so the video path could fail on a
    # download that had already succeeded.
    stage = tempfile.mkdtemp(prefix=".bili_", dir=outdir)

    for item in items:
        bv = item["bv"]
        name = safe_filename(item["label"]) or bv

        view, err = get_view(bv)
        if not view:
            emit("FAIL|%s|%s|view api failed (%s)" % (bv, name, err))
            fail += 1
            continue

        # A multi-P video has one cid PER PART. The top-level "cid" and
        # "duration" describe the whole video, not one part -- so using them
        # for part 1 downloads the wrong segment and then compares it
        # against the TOTAL duration, which always fails the >2s check.
        # Pick the requested page and use that page's own cid and duration.
        pages = view.get("pages") or []
        page_no = args.page
        page = None
        if pages:
            if page_no < 1 or page_no > len(pages):
                emit("FAIL|%s|%s|page %d out of range (video has %d parts)"
                     % (bv, name, page_no, len(pages)))
                fail += 1
                continue
            page = pages[page_no - 1]
            if len(pages) > 1:
                emit("INFO|%s|multi-P video (%d parts), using part %d"
                     % (bv, len(pages), page_no))
        cid = (page or {}).get("cid") or view.get("cid")
        src_dur = float((page or {}).get("duration") or view.get("duration") or 0)
        if not cid:
            emit("FAIL|%s|%s|no cid" % (bv, name))
            fail += 1
            continue

        src_url = ""
        src_kind = ""
        src_bps = 0
        expected = 0

        if args.audio:
            data = playurl(bv, cid, 16)
            audio = ((data or {}).get("data") or {}).get("dash", {}).get("audio") or []
            if audio:
                best = max(audio, key=lambda a: a.get("bandwidth") or 0)
                src_url = best.get("baseUrl") or best.get("base_url") or ""
                src_kind = "dash-audio"
                src_bps = int(best.get("bandwidth") or 0)
            if not src_url:
                # Fallback: muxed html5 mp4, then pull the audio out.
                data = playurl(bv, cid, 0, "&platform=html5&high_quality=1")
                durl = ((data or {}).get("data") or {}).get("durl") or []
                if durl:
                    src_url = durl[0].get("url") or ""
                    expected = int(durl[0].get("size") or 0)
                    src_kind = "muxed-mp4"
            if not src_url:
                emit("FAIL|%s|%s|no audio stream and no muxed fallback" % (bv, name))
                fail += 1
                continue
            dst = os.path.join(outdir, name + ".mp3")
        else:
            data = playurl(bv, cid, 0, "&platform=html5&high_quality=1")
            durl = ((data or {}).get("data") or {}).get("durl") or []
            if not durl:
                emit("FAIL|%s|%s|playurl returned no durl" % (bv, name))
                fail += 1
                continue
            src_url = durl[0].get("url") or ""
            expected = int(durl[0].get("size") or 0)
            src_kind = "muxed-mp4"
            dst = os.path.join(outdir, name + ".mp4")

        if os.path.isfile(dst) and not args.overwrite:
            emit("SKIP|%s|%s|exists (use --overwrite)" % (bv, name))
            skip += 1
            continue

        tmp = os.path.join(stage, name + ".src")
        got, err = http_stream_to_file(src_url, tmp, timeout=600,
                                       expected_size=expected, referer=BILI_HOME)
        if not got:
            emit("FAIL|%s|%s|download failed (%s)" % (bv, name, err))
            fail += 1
            continue

        if args.audio:
            converted, err = ffmpeg_to_mp3(tmp, dst, args.bitrate)
            if not converted:
                emit("FAIL|%s|%s|%s" % (bv, name, err))
                fail += 1
                continue
        else:
            try:
                os.replace(tmp, dst)
            except OSError as e:
                emit("FAIL|%s|%s|cannot write output (%s)" % (bv, name, e))
                fail += 1
                continue

        dur = ffprobe_duration(dst)
        if src_dur > 0 and dur > 0 and abs(dur - src_dur) > 2.0:
            emit("FAIL|%s|%s|duration mismatch got=%.1fs want=%.1fs"
                 % (bv, name, dur, src_dur))
            fail += 1
            continue

        size = os.path.getsize(dst)
        if size < 1024:
            emit("FAIL|%s|%s|output too small" % (bv, name))
            fail += 1
            continue

        kbps = int(round(src_bps / 1000)) if src_bps else 0
        emit("OK|%s|%s|%dk|%.2fMB|%.1fs|%s" % (bv, name, kbps, size / 1048576.0, dur, src_kind))
        ok += 1

        if not args.keep_source and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

    # Remove leftovers, not just the directory: a failed download leaves its
    # .src file behind, and os.rmdir() on a non-empty directory fails
    # silently, so the staging dir stayed in the user's output folder.
    try:
        for leftover in os.listdir(stage):
            try:
                os.remove(os.path.join(stage, leftover))
            except OSError:
                pass
        os.rmdir(stage)
    except OSError:
        pass

    emit("SUMMARY|ok=%d|skip=%d|fail=%d" % (ok, skip, fail))
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    main()
