"""
netease.py -- fetch a NetEase Cloud Music track as MP3 (or FLAC) without login.

Why a third-party resolver: music.163.com's own endpoints give anonymous
clients only 128 kbps, and /song/media/outer/url now returns an HTML page.
The GD Studio resolver still answers with the real 320 kbps MP3 and 864 kbps
FLAC for the same song id. No cookie, no login.

Quality is reported honestly: the API's returned "br" is what you actually
got, which may be lower than requested when the track has no 320k master.

Output (stdout), one line per item:
    OK|id|label|srcBr|dstMB|durationSec|format
    SKIP|id|label|exists
    FAIL|id|label|reason
    PICK|id|name|artist          (when searching by keyword)
    SUMMARY|ok=N|skip=N|fail=N

Usage:
    python3 netease.py --query "Post Malone Psycho"
    python3 netease.py --id 540596309 --label "Psycho"
    python3 netease.py --manifest list.txt
    python3 netease.py --id 540596309 --flac
"""

import argparse
import json
import os
import sys
import tempfile
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dl_common import (  # noqa: E402
    UA,
    emit,
    ensure_dir,
    ffmpeg_to_mp3,
    ffprobe_duration,
    first_matching_candidate,
    http_get,
    http_json,
    http_stream_to_file,
    requested_markers,
    resolve_download_dir,
    safe_filename,
)

RESOLVER = "https://music-api.gdstudio.xyz/api.php"
RESOLVER_HOME = "https://music.gdstudio.xyz/"


def resolver_get(url, retries=2):
    """GET the resolver, but treat 5xx as retryable with backoff.

    Measured 2026-12-05: music-api.gdstudio.xyz returns nginx 503 for
    types=url while the same host answers types=search fine, and it recovers
    after tens of seconds. http_json() only does a fixed 0.6s/1.2s retry, so
    a transient 503 looks exactly like "track unavailable" and the caller
    wrongly gives up on a song that is actually downloadable.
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


def search_netease(query, count=5):
    url = ("%s?types=search&source=netease&name=%s&count=%d&pages=1"
           % (RESOLVER, urllib.parse.quote(query), count))
    data = resolver_get(url)
    if isinstance(data, list):
        return data
    # Resolver is down (measured 2026-12-06: gdstudio 503s on everything).
    # NetEase's OWN search API still works -- use it.
    return search_netease_official(query, count)


def search_netease_official(query, count=5, attempts=4, gap=9.0):
    """NetEase's own cloudsearch API -- the fallback when the resolver is down.

    Measured 2026-12-06:
      * GET /api/cloudsearch/pc?s=<q>&type=1&limit=N works and returns full
        metadata (id / name / ar / fee / dt).
      * BUT it is aggressively rate-limited: a burst of requests gets
        {"code":-462} (a risk-control page, NOT data). Waiting ~8-15s and
        retrying gets through.
      * http_json() does NOT fail loudly here -- the risk-control body is
        itself valid JSON. So the verdict must come from the `code` field
        and a non-empty result.songs, never from "did it raise".

    Returns a list shaped like the resolver's output, so the caller does not
    care which path produced it:
        [{"id":..., "name":..., "artist":[...], "fee":..., "duration_ms":...}, ...]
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
                out_rows = []
                for s in songs:
                    out_rows.append({
                        "id": str(s.get("id")),
                        "name": s.get("name") or "",
                        "artist": [a.get("name") or ""
                                   for a in (s.get("ar") or [])],
                        "fee": s.get("fee"),
                        "duration_ms": s.get("dt") or 0,
                    })
                return out_rows
            emit("INFO|official_search_retry|attempt=%d|rate_limited" % (attempt + 1))
        else:
            emit("INFO|official_search_retry|attempt=%d|fetch_failed" % (attempt + 1))
        if attempt < attempts - 1:
            time.sleep(gap)
    return []


def resolve_url(song_id, br):
    url = "%s?types=url&source=netease&id=%s&br=%d" % (RESOLVER, song_id, br)
    return resolver_get(url)



def resolve_url_direct(song_id, br, attempts=5, gap=18.0):
    """Fallback: NetEase's own /song/media/outer/url, no third-party resolver.

    Measured 2026-12-06: when music-api.gdstudio.xyz is down (nginx 503 on
    both types=search and types=url), the official endpoint still serves real
    audio -- but ONLY for specific request shapes:

      * User-Agent must be an **Android** mobile UA. Desktop and iPhone UAs
        get a JSON body {"code":-462,"verifyType":40} (risk control),
        not audio.
      * br=320 succeeds; br=128 was refused for the same UA.
      * The risk control is transient but TIGHTER than the search API:
        measured 3 consecutive attempts (0s / 15s / 25s apart) were all
        blocked, and only the built-in long-backoff retry got through.
        So this function waits `gap` seconds between attempts.

    Limit: for tracks whose NetEase metadata says fee=1 (VIP), an anonymous
    client receives a **30-second preview**, not the full track. The caller
    MUST compare the duration against song_duration() and reject a preview.

    Also note: what comes back is **128k**, whatever br was requested.
    """
    ua = ("Mozilla/5.0 (Linux; Android 10) AppleWebKit/537.36 (KHTML, like Gecko)"
          " Chrome/120 Mobile Safari/537.36")
    url = ("https://music.163.com/song/media/outer/url?id=%s&br=%d"
           % (song_id, br))
    last = ""
    for attempt in range(attempts):
        req = urllib.request.Request(
            url, headers={"User-Agent": ua, "Referer": "https://music.163.com/"})
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "audio" in ctype or "octet-stream" in ctype:
                    return resp.geturl(), ""
                last = "risk_control"
        except Exception as exc:  # noqa: BLE001
            last = "%s: %s" % (type(exc).__name__, str(exc)[:80])
        if attempt < attempts - 1:
            time.sleep(gap)
    return None, last or "no_url"



def stream_to_file(url, dest, referer=None):
    """Minimal streaming download with Range resume (no third-party resolver).

    Used only by the direct fallback path. Returns (ok, error).
    """
    ua = ("Mozilla/5.0 (Linux; Android 10) AppleWebKit/537.36 (KHTML, like Gecko)"
          " Chrome/120 Mobile Safari/537.36")
    headers = {"User-Agent": ua}
    if referer:
        headers["Referer"] = referer
    for _ in range(6):
        have = 0
        if os.path.exists(dest):
            have = os.path.getsize(dest)
        h = dict(headers)
        if have:
            h["Range"] = "bytes=%d-" % have
        try:
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=180) as resp:
                mode = "ab" if have and resp.status == 206 else "wb"
                with open(dest, mode) as fh:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        fh.write(chunk)
            return True, ""
        except Exception as exc:  # noqa: BLE001
            err = "%s: %s" % (type(exc).__name__, str(exc)[:80])
            time.sleep(2)
    return False, err


def song_duration(song_id):
    """Authoritative duration from NetEase's own metadata API (seconds).

    Measured 2026-12-06: /api/song/detail?ids=[<id>] returns name, duration
    and fee for free tracks. Some ids come back with a null `name` -- that is
    a property of that track's metadata, not a broken request, so the
    duration is still usable.
    """
    data = http_json("https://music.163.com/api/song/detail?ids=[%s]" % song_id,
                     headers={"Referer": "https://music.163.com/"})
    try:
        return float(data["songs"][0]["duration"]) / 1000.0
    except Exception:
        return 0.0


def song_fee(song_id):
    """Copyright flag from NetEase metadata: 8 or 0 = free, 1 = VIP.

    Used to decide up front whether the anonymous direct path can yield the
    full track or only a 30-second preview.
    """
    data = http_json("https://music.163.com/api/song/detail?ids=[%s]" % song_id,
                     headers={"Referer": "https://music.163.com/"})
    try:
        return data["songs"][0].get("fee")
    except Exception:
        return None


def song_meta(song_id):
    """(duration_seconds, fee) from ONE metadata request.

    song_duration() and song_fee() both call /api/song/detail for the same
    id and each returns one field, so asking for both cost two requests
    for one answer. This helper asks once and returns both.

    Returns (0.0, None) when the metadata is unavailable -- callers must
    treat duration 0.0 as "unknown", not "zero-length track".
    """
    data = http_json("https://music.163.com/api/song/detail?ids=[%s]" % song_id,
                     headers={"Referer": "https://music.163.com/"})
    try:
        song = data["songs"][0]
        return float(song.get("duration") or 0) / 1000.0, song.get("fee")
    except Exception:
        return 0.0, None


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
            if head.isdigit():
                items.append({"id": head, "query": "", "label": label})
            else:
                items.append({"id": "", "query": head, "label": label})
    return items


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--query", default="")
    ap.add_argument("--id", default="")
    ap.add_argument("--expect-artist", default="",
                    help="only accept candidates whose artist matches this")
    ap.add_argument("--manifest", default="")
    ap.add_argument("--label", default="")
    ap.add_argument("--outdir", default="")
    ap.add_argument("--br", type=int, default=320, choices=[128, 192, 320])
    ap.add_argument("--bitrate", default="320k", help="mp3 output bitrate after FLAC decode")
    ap.add_argument("--flac", action="store_true", help="keep FLAC, no mp3 transcode")
    ap.add_argument("--overwrite", action="store_true")
    ap.add_argument("--keep-source", action="store_true")
    args = ap.parse_args()

    outdir = args.outdir or resolve_download_dir()
    if not outdir or not os.path.isdir(outdir):
        emit("FAIL|-|-|could not resolve download dir; pass --outdir")
        emit("SUMMARY|ok=0|skip=0|fail=1")
        sys.exit(1)
    ensure_dir(outdir)

    items = []
    if args.id:
        items.append({"id": args.id, "query": "", "label": args.label})
    if args.query:
        items.append({"id": "", "query": args.query, "label": args.label})
    if args.manifest:
        if not os.path.isfile(args.manifest):
            emit("FAIL|-|-|manifest not found")
            emit("SUMMARY|ok=0|skip=0|fail=1")
            sys.exit(1)
        items.extend(load_manifest(args.manifest))
    if not items:
        emit("FAIL|-|-|nothing to do (pass --query/--id/--manifest)")
        emit("SUMMARY|ok=0|skip=0|fail=1")
        sys.exit(1)

    ok = skip = fail = 0
    # Stage inside outdir on purpose: a system temp dir (e.g. /tmp) is usually a
    # different filesystem, and os.replace() across filesystems raises
    # EXDEV ("Invalid cross-device link") -- which loses the download entirely.
    stage = tempfile.mkdtemp(prefix=".netease_", dir=outdir)

    for item in items:
        song_id = item["id"]
        name = safe_filename(item["label"])

        if not song_id:
            candidates = search_netease(item["query"], 5)
            if not candidates:
                emit("FAIL|-|%s|search returned nothing" % item["query"])
                fail += 1
                continue
            # First candidate that passes the identity check -- do not keep
            # collecting candidates to compare bitrates.
            hit, skipped = first_matching_candidate(
                candidates, expect_artist=args.expect_artist,
                allow=requested_markers(item["query"]))
            for cand, reason in skipped:
                emit("SKIP_CAND|%s|%s|%s" % (cand.get("id"), cand.get("name"), reason))
            if not hit:
                emit("FAIL|-|%s|no candidate passed the identity check" % item["query"])
                fail += 1
                continue
            song_id = str(hit.get("id"))
            if not name:
                name = safe_filename(str(hit.get("name") or ""))
            emit("PICK|%s|%s|%s" % (song_id, hit.get("name"),
                                    "/".join(hit.get("artist") or [])))
            if hit.get("duration_ms"):
                item["known_duration"] = float(hit["duration_ms"]) / 1000.0
            if hit.get("fee") is not None:
                item["known_fee"] = hit.get("fee")

        if not name:
            name = song_id

        # The search hit already carried duration and fee. Asking the
        # metadata endpoint again for the same id is a wasted request on a
        # rate-limited API, so reuse what we have and only fall back to the
        # network when the id came from --id / a manifest.
        src_dur = float(item.get("known_duration") or 0.0)
        fee = item.get("known_fee")
        if src_dur <= 0 or fee is None:
            net_dur, net_fee = song_meta(song_id)
            if src_dur <= 0:
                src_dur = net_dur
            if fee is None:
                fee = net_fee

        ext = ".flac" if args.flac else ".mp3"
        dst = os.path.join(outdir, name + ext)
        if os.path.isfile(dst) and not args.overwrite:
            emit("SKIP|%s|%s|exists (use --overwrite)" % (song_id, name))
            skip += 1
            continue

        want_br = 999 if args.flac else args.br


        res = resolve_url(song_id, want_br)
        direct = False
        if not res or not res.get("url"):
            # Resolver down or answering without a URL? Try NetEase's own
            # endpoint before giving up.
            # Measured 2026-12-05: this path needs an Android mobile UA and
            # br=320; desktop/iPhone UAs get JSON risk-control instead.
            # fee=1 means NetEase restricts this track for anonymous
            # clients: the direct endpoint then serves a 30-second PREVIEW,
            # not the song. Downloading it wastes the request and produces a
            # file that the duration check below would reject anyway -- so
            # say so plainly instead of downloading 30 seconds of audio.
            if fee == 1:
                emit("FAIL|%s|%s|vip_preview_only (NetEase fee=1: the "
                     "anonymous direct path serves a 30s preview, not the "
                     "full track; use bilibili.py --audio)" % (song_id, name))
                fail += 1
                continue
            durl, derr = resolve_url_direct(song_id, want_br)
            if durl:
                emit("INFO|direct_fallback|%s|using music.163.com outer/url"
                     % song_id)
                res = {"url": durl, "br": want_br}
                direct = True
            elif res is None:
                emit("FAIL|%s|%s|resolver_unavailable (%s; fall back to "
                     "bilibili.py --audio)" % (song_id, name, derr))
                fail += 1
                continue
            else:
                emit("FAIL|%s|%s|no url (track may be region-locked, grey, "
                     "or removed)" % (song_id, name))
                fail += 1
                continue


        src_br = int(res.get("br") or 0)
        try:
            src_size = int(res.get("size") or 0)
        except (TypeError, ValueError):
            src_size = 0

        tmp = os.path.join(stage, name + ".src")
        if direct:
            got, err = stream_to_file(res["url"], tmp,
                                       referer="https://music.163.com/")
        else:
            got, err = http_stream_to_file(res["url"], tmp, timeout=300,
                                           expected_size=src_size,
                                           referer="https://music.163.com/")
        if not got:
            emit("FAIL|%s|%s|download failed (%s)" % (song_id, name, err))
            fail += 1
            continue

        is_flac = False
        try:
            with open(tmp, "rb") as fh:
                is_flac = fh.read(4) == b"fLaC"
        except OSError:
            pass

        if is_flac and not args.flac:
            ok_conv, err = ffmpeg_to_mp3(tmp, dst, args.bitrate)
            if not ok_conv:
                emit("FAIL|%s|%s|%s" % (song_id, name, err))
                fail += 1
                continue
            try:
                os.remove(tmp)
            except OSError:
                pass
        else:
            try:
                os.replace(tmp, dst)
            except OSError as e:
                emit("FAIL|%s|%s|cannot write output (%s)" % (song_id, name, e))
                fail += 1
                continue

        dur = ffprobe_duration(dst)
        if src_dur > 0 and dur > 0 and abs(dur - src_dur) > 2.0:
            emit("FAIL|%s|%s|duration mismatch got=%.1fs want=%.1fs"
                 % (song_id, name, dur, src_dur))
            fail += 1
            continue

        size = os.path.getsize(dst)
        if size < 1024:
            emit("FAIL|%s|%s|output too small" % (song_id, name))
            fail += 1
            continue


        fmt = "flac" if (is_flac and args.flac) else "mp3"
        # Report the bitrate we actually GOT, not the one we asked for.
        # The direct fallback returns the real stream even when br=320 was
        # requested, and NetEase may hand back a lower rate (measured:
        # 128k for a br=320 request). Reporting the request would lie.
        if direct and dur > 0:
            actual_br = int(size * 8 / dur / 1000)
            if abs(actual_br - src_br) > 30:
                emit("INFO|br_mismatch|requested=%dk actual=%dk"
                     % (src_br, actual_br))
            src_br = actual_br
        emit("OK|%s|%s|%dk|%.2fMB|%.1fs|%s"
             % (song_id, name, src_br, size / 1048576.0, dur, fmt))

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
