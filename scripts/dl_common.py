"""
dl_common.py -- shared helpers for the media-download skill.

Cross-platform (Windows / macOS / Linux). Standard library only.
No third-party imports on purpose: this must run before anything is pip-installed.

Provides:
    HTTP          http_get / http_json / http_stream_to_file
    Tool lookup   find_tool (ffmpeg / ffprobe / yt-dlp, with per-OS fallbacks)
    Media probe   ffprobe_info / ffprobe_duration
    Paths         resolve_download_dir, safe_filename
    Bilibili      get_buvid3 (the cookie that actually decides 412 vs 200)
    Network       discover_proxies, local_proxy_candidates, tls_probe
"""

import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

DEFAULT_TIMEOUT = 20

# ---------------------------------------------------------------- output ----


def _force_utf8_stdout():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_force_utf8_stdout()


def emit(line):
    """One machine-readable line. The caller parses these, so never decorate."""
    print(line, flush=True)


def fail(reason, exit_code=1):
    emit("FAIL|-|" + reason)
    emit("SUMMARY|ok=0|skip=0|fail=1")
    sys.exit(exit_code)


# ------------------------------------------------------------------ http ----


def _opener(headers=None, proxy=None):
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        handlers.append(urllib.request.ProxyHandler())
    req_headers = {"User-Agent": UA, "Accept-Encoding": "identity"}
    if headers:
        req_headers.update(headers)
    opener = urllib.request.build_opener(*handlers)
    return opener, req_headers


def http_get(url, headers=None, timeout=DEFAULT_TIMEOUT, retries=2, proxy=None):
    """GET -> bytes. Returns None on failure (never raises)."""
    opener, hdrs = _opener(headers, proxy)
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with opener.open(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last = "HTTP %s" % e.code
            if e.code in (400, 401, 403, 404, 410):
                break
        except Exception as e:  # noqa: BLE001 - we want the reason string
            last = "%s: %s" % (type(e).__name__, str(e)[:120])
        if attempt < retries:
            time.sleep(0.6 * (attempt + 1))
    emit("INFO|fetch_failed|%s|%s" % (url.split("/")[2] if "//" in url else url, last))
    return None


def http_json(url, headers=None, timeout=DEFAULT_TIMEOUT, retries=2, proxy=None):
    raw = http_get(url, headers=headers, timeout=timeout, retries=retries, proxy=proxy)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return None


def http_stream_to_file(url, dest, headers=None, timeout=60, expected_size=0,
                        proxy=None, referer=None, resume=True, max_rounds=200,
                        max_stalled=5, size_slack=65536):
    """Download to dest. Returns (bytes_written, error_string).

    Resumes with HTTP Range when the connection drops mid-stream.

    Why this matters: a 40 MB FLAC routinely loses its connection after a few
    tens of MB. Without Range the transfer restarts from byte 0 every single
    time, so it never completes no matter how many retries you spend. With
    Range we continue from the byte we already have and actually finish.

    Two counters, on purpose:
        max_rounds   -- total resume rounds (a big file may need many)
        max_stalled  -- consecutive rounds with ZERO new bytes

    A round that made progress does not consume the stall budget. Counting
    successful partial reads as "retries" is how a resumable download ends up
    giving up at 5.6 MB of a 20 MB file: 8 rounds x 700 KB per round.

    Size verdict uses a fixed 64 KB slack, NOT a percentage. The expected
    size comes from the source's own metadata (NetEase resolver `size`,
    Bilibili `durl[].size`) and is an exact byte count, so a 2% tolerance
    would happily accept a file that is 400 KB short of complete.

    The `.part` file is kept across rounds on purpose -- deleting it throws
    away the progress that makes the resume possible.
    """
    hdrs = dict(headers or {})
    if referer:
        hdrs["Referer"] = referer
    opener, base_hdrs = _opener(hdrs, proxy)
    hdrs = base_hdrs
    tmp = dest + ".part"
    last = ""
    rounds = 0
    stalled = 0

    def _complete(got):
        if not expected_size:
            return True
        return abs(got - expected_size) <= size_slack

    while rounds < max_rounds:
        rounds += 1
        have = os.path.getsize(tmp) if os.path.exists(tmp) else 0
        if expected_size and have >= expected_size - size_slack:
            os.replace(tmp, dest)
            return have, ""

        req_hdrs = dict(hdrs)
        if resume and have:
            req_hdrs["Range"] = "bytes=%d-" % have

        before = have
        try:
            req = urllib.request.Request(url, headers=req_hdrs)
            with opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                if have and status != 206:
                    # Server ignored our Range header: the response is the whole
                    # file, so the local part is meaningless. Start over once.
                    have = 0
                    if os.path.exists(tmp):
                        os.remove(tmp)
                mode = "ab" if have else "wb"
                with open(tmp, mode) as fh:
                    while True:
                        chunk = resp.read(262144)
                        if not chunk:
                            break
                        fh.write(chunk)
                        have += len(chunk)

            got = os.path.getsize(tmp)
            if expected_size and got > expected_size + size_slack:
                # Overshoot means corrupt bytes, not a short read.
                last = "size overshoot got=%d want=%d" % (got, expected_size)
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                stalled += 1
            elif got > before:
                # Real progress: the stall budget is refreshed.
                stalled = 0
                last = "partial got=%d want=%d" % (got, expected_size)
            else:
                stalled += 1
                last = "no progress at %d bytes" % got

            if _complete(got):
                os.replace(tmp, dest)
                return got, ""

        except urllib.error.HTTPError as e:
            last = "HTTP %s" % e.code
            stalled += 1
            if e.code not in (408, 429, 500, 502, 503, 504):
                break
        except Exception as e:  # noqa: BLE001
            last = "%s: %s" % (type(e).__name__, str(e)[:120])
            now = os.path.getsize(tmp) if os.path.exists(tmp) else 0
            if now > before:
                stalled = 0
            else:
                stalled += 1

        if stalled >= max_stalled:
            break
        time.sleep(0.5)

    try:
        if os.path.exists(tmp):
            os.remove(tmp)
    except OSError:
        pass
    return 0, last


# ------------------------------------------------------------ tool lookup ---


def find_tool(name):
    """Locate an executable on PATH, then in well-known per-OS install dirs.

    Never hardcode a version number or a drive letter: those move.
    """
    found = shutil.which(name)
    if found:
        return found

    home = os.path.expanduser("~")
    candidates = []

    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        program = os.environ.get("ProgramFiles", r"C:\Program Files")
        program_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        if local:
            candidates += [
                os.path.join(local, "Microsoft", "WinGet", "Links", name + ".exe"),
                os.path.join(local, "Programs", name, name + ".exe"),
                os.path.join(home, "scoop", "shims", name + ".exe"),
                os.path.join(home, "AppData", "Roaming", "npm", name + ".cmd"),
            ]
        if program:
            candidates.append(os.path.join(program, "ffmpeg", "bin", name + ".exe"))
        if program_x86:
            candidates.append(os.path.join(program_x86, "ffmpeg", "bin", name + ".exe"))
        if os.environ.get("ChocolateyInstall"):
            candidates.append(os.path.join(os.environ["ChocolateyInstall"], "bin", name + ".exe"))
        # yt-dlp standalone binaries
        for sub in ("yt-dlp", "Tools", "bin"):
            candidates.append(os.path.join(local, "Microsoft", "WinGet", "Links",
                                          "yt-dlp.exe" if sub == "yt-dlp" else name + ".exe"))
    elif sys.platform == "darwin":
        candidates += [
            "/opt/homebrew/bin/" + name,
            "/usr/local/bin/" + name,
            os.path.expanduser("~/Library/Python/3.9/bin/" + name),
            os.path.expanduser("~/.local/bin/" + name),
        ]
    else:
        candidates += [
            "/usr/bin/" + name,
            "/usr/local/bin/" + name,
            "/snap/bin/" + name,
            "/var/lib/flatpak/exports/bin/" + name,
            os.path.expanduser("~/.local/bin/" + name),
        ]

    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def find_ytdlp():
    """yt-dlp as a command, or as `python -m yt_dlp`."""
    exe = find_tool("yt-dlp")
    if exe:
        return [exe]
    for py in ("python3", "python"):
        path = shutil.which(py)
        if not path:
            continue
        try:
            out = subprocess.run([path, "-m", "yt_dlp", "--version"],
                                 capture_output=True, text=True, timeout=30)
            if out.returncode == 0 and out.stdout.strip():
                return [path, "-m", "yt_dlp"]
        except Exception:
            continue
    return None


# ------------------------------------------------------------ media probe ---


def ffprobe_info(path):
    """Full ffprobe summary as a dict, or None when ffprobe is unavailable."""
    ffprobe = find_tool("ffprobe")
    if not ffprobe or not os.path.isfile(path):
        return None
    cmd = [
        ffprobe, "-v", "error",
        "-show_entries",
        "stream=index,codec_type,codec_name,bit_rate,channels,sample_rate,width,height",
        "-show_entries", "format=duration,size,bit_rate",
        "-of", "json", path,
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except Exception:
        return None
    if out.returncode != 0:
        return None
    try:
        return json.loads(out.stdout)
    except Exception:
        return None


def ffprobe_duration(path):
    info = ffprobe_info(path)
    if not info:
        return 0.0
    try:
        return float(info.get("format", {}).get("duration") or 0)
    except (TypeError, ValueError):
        return 0.0


def audio_stream_info(path):
    """First audio stream: (codec_name, bit_rate, channels, sample_rate)."""
    info = ffprobe_info(path)
    if not info:
        return ("", 0, 0, 0)
    for st in info.get("streams", []):
        if st.get("codec_type") == "audio":
            try:
                br = int(st.get("bit_rate") or 0)
            except (TypeError, ValueError):
                br = 0
            return (st.get("codec_name", ""), br,
                    int(st.get("channels") or 0), int(st.get("sample_rate") or 0))
    return ("", 0, 0, 0)


def ffmpeg_to_mp3(src, dst, bitrate="320k", extra=None):
    """Transcode to mp3. Returns (ok, error_string)."""
    ffmpeg = find_tool("ffmpeg")
    if not ffmpeg:
        return False, "ffmpeg not found"
    cmd = [ffmpeg, "-v", "error", "-y", "-i", src, "-vn", "-map_metadata", "0",
           "-c:a", "libmp3lame", "-b:a", bitrate]
    if extra:
        cmd += extra
    cmd.append(dst)
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except Exception as e:  # noqa: BLE001
        return False, "ffmpeg %s" % type(e).__name__
    if out.returncode != 0:
        return False, "ffmpeg exit %d %s" % (out.returncode, (out.stderr or "")[:120])
    if not os.path.isfile(dst) or os.path.getsize(dst) < 1024:
        return False, "output too small"
    return True, ""


# ----------------------------------------------------------------- paths ----


# ------------------------------------------------------- candidate picking ---

# Title tokens that mark a search hit as NOT the recording we were asked for.
# ASCII tokens are matched on word boundaries: "cover" must not fire on
# "Discover", and "nightcore" must not fire on "Nightcoredreams".
_EXCLUDE_ASCII = ("instrumental", "off vocal", "offvocal", "karaoke",
                  "cover", "nightcore", "dj", "remix", "live", "demo",
                  "acoustic", "mashup", "bootleg", "extended", "type beat",
                  "ok版", "ktv")
_EXCLUDE_CJK = ("伴奏", "纯音乐", "纯钢琴", "翻唱", "降调", "加速",
                "歌单", "合集", "钢琴独奏", "原声带", "现场", "舞曲",
                "混音", "dj版", "版本合集", "原琴演奏", "原琴", "演奏版",
                "独奏", "填词版", "au版")

# Markers the USER may legitimately ask for by name.
# If the query itself contains one of these ("晴天 live", "九万字 DJ版"),
# the user explicitly wants that version -> do NOT exclude a candidate for
# carrying the same marker. This is the "explicit request wins" rule;
# without it the tool would refuse the exact version the user asked for.
# (Adopted from the geekma/music-download-skill skill, same idea.)
_REQUESTABLE = ("dj", "dj版", "remix", "live", "现场", "现场版", "cover",
                "翻唱", "伴奏", "伴奏版", "instrumental", "纯音乐",
                "pure music", "纯钢琴", "钢琴独奏", "ktv", "ok版", "demo",
                "acoustic", "mashup", "bootleg", "extended", "type beat",
                "nightcore", "加速", "降调")


def _marker_in_title(title, token):
    """Does the title carry the token as a version marker?

    A marker can be pure ASCII ("live"), pure CJK ("伴奏") or MIXED
    ("dj版", "au版", "ok版"). Two rules, applied uniformly:

      * ASCII markers match on word boundaries, so "cover" does not fire on
        "Discover" and "nightcore" does not fire on "Nightcoredreams".
      * Everything else matches on case-insensitive SUBSTRING, because the
        Latin half of a mixed marker is routinely written in any case:
        "DJ版" / "dj版" / "Dj版" are the same marker.

    The earlier implementation compared CJK and mixed markers against the
    ORIGINAL (un-lowered) title, so "AU版" escaped the exclusion list while
    "au版" did not -- the same marker, two verdicts, decided by
    capitalisation.
    """
    low = (title or "").lower()
    tok = (token or "").lower()
    if not tok:
        return False
    if tok.isascii():
        return bool(re.search(r"(?<![a-z])%s(?![a-z])" % re.escape(tok), low))
    return tok in low


def _has_marker(title, markers):
    """Does this title carry one of the given version markers?"""
    for tok in markers or ():
        if _marker_in_title(title, tok):
            return True
    return False


def _is_requested(token, allow):
    """Was this exclusion token explicitly asked for by the user?

    allow holds the version markers the user's own query named. A token is
    requested when it matches one of them exactly, or when one of them is a
    substring of it (or vice versa).

    The substring rule matters for COMPOUND markers: the user types
    "九万字DJ版", the exclusion list holds "dj版" and the request set holds
    "dj". Without the substring rule the candidate carrying the very
    version the user asked for was excluded as "excluded:dj版" -- the
    request exempted the ASCII half but not the compound token.
    """
    tok = (token or "").lower()
    if not tok:
        return False
    for a in allow or ():
        a = (a or "").lower()
        if not a:
            continue
        if a == tok or a in tok or tok in a:
            return True
    return False


def requested_markers(query):
    """Which version markers does the USER's own query ask for?

    Returns a set of marker strings (lowercased). A candidate carrying one
    of these markers is NOT excluded, because the user explicitly named that
    version ("晴天 live" -> a Live recording is wanted, not the studio one).

    This is what keeps the tool from refusing the exact version requested.
    """
    low = (query or "").lower()
    found = set()
    for tok in _REQUESTABLE:
        if tok.isascii():
            if re.search(r"(?<![a-z])%s(?![a-z])" % re.escape(tok), low):
                found.add(tok)
        elif tok.lower() in low:
            found.add(tok)
    return found


def candidate_identity_ok(title, artist="", expect_artist=None, allow=None):
    """Identity check for ONE search hit.

    Returns (ok, reason). ok=False means "skip this candidate, keep looking".

    The checks, in order:
      1. the title carries no version marker (instrumental / cover / DJ /
         live / karaoke / remix ...) -- UNLESS the user asked for that
         version by name (see `allow`)
      2. the artist matches what was asked for (when expect_artist is given)

    Duration is NOT checked here -- the caller compares it against the
    reference duration from the platform metadata, which is a different axis.

    `allow` is the set returned by requested_markers() for the user's query.
    """
    allow = allow or set()
    for tok in _EXCLUDE_ASCII:
        if _is_requested(tok, allow):
            continue
        if _marker_in_title(title, tok):
            return False, "excluded:%s" % tok
    for tok in _EXCLUDE_CJK:
        if _is_requested(tok, allow):
            continue
        if _marker_in_title(title, tok):
            return False, "excluded:%s" % tok
    if expect_artist:
        want = expect_artist.lower()
        got = (artist or "").lower()
        if want not in got:
            return False, "artist_mismatch"
    return True, ""


def _artist_text(cand, artist_key):
    """Artist field -> plain text. Accepts a string or a list of strings/dicts."""
    val = cand.get(artist_key) or ""
    if isinstance(val, list):
        parts = []
        for item in val:
            if isinstance(item, dict):
                parts.append(str(item.get("name") or ""))
            else:
                parts.append(str(item))
        return "/".join(p for p in parts if p)
    return str(val)


def first_matching_candidate(candidates, expect_artist=None, title_key="name",
                             artist_key="artist", allow=None):
    """First candidate that passes the identity check.

    This is the "用户没规定码率时,抓到的第一个符合的对象就行" rule, in code:
    take the first candidate that is actually the requested recording, and
    stop. Do NOT keep collecting candidates to compare bitrates.

    `allow` = version markers the user asked for by name (requested_markers).

    Returns (chosen, skipped) where skipped is a list of (candidate, reason).
    """
    skipped = []
    cands = list(candidates or [])
    # Pass 1: a candidate that carries the marker the USER asked for is a
    # better match than one without it, even if the latter ranked first.
    # Example: query "九万字DJ" -> pick the DJ recording, not the studio one.
    if allow:
        for cand in cands:
            title = str(cand.get(title_key) or "")
            artist = _artist_text(cand, artist_key)
            ok, reason = candidate_identity_ok(title, artist, expect_artist, allow)
            if ok and _has_marker(title, allow):
                for other in cands:
                    if other is cand:
                        continue
                    otitle = str(other.get(title_key) or "")
                    oartist = _artist_text(other, artist_key)
                    ook, oreason = candidate_identity_ok(
                        otitle, oartist, expect_artist, allow)
                    if ook:
                        skipped.append((other, "deprioritised:no-requested-marker"))
                    else:
                        skipped.append((other, oreason))
                # The chosen candidate is not a "skip" -- drop it from the list.
                skipped = [s for s in skipped if s[0] is not cand]
                return cand, skipped
    # Pass 2: plain first-match rule.
    for cand in cands:
        title = str(cand.get(title_key) or "")
        artist = _artist_text(cand, artist_key)
        ok, reason = candidate_identity_ok(title, artist, expect_artist, allow)
        if ok:
            return cand, skipped
        skipped.append((cand, reason))
    return None, skipped


# Windows reserved device names -- a file with any of these as its stem
# cannot be created, even with an extension ("CON.mp3" fails too).
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def safe_filename(name, max_len=120):
    """Cross-platform safe file stem (no extension).

    Handles the Windows rules that matter for a file we are about to create:
      * illegal characters  <>:"/\\|?*
      * a trailing dot or space (Windows silently strips them -> the written
        name would not match the one we printed)
      * reserved device names (CON, PRN, AUX, NUL, COM1-9, LPT1-9) -- these
        cannot exist on Windows at all, extension or not
      * the 260-character path limit -> the stem is capped at 120
    """
    if not name:
        return ""
    name = re.sub(r"[\r\n\t]+", " ", str(name)).strip()
    bad = '<>:"/\\|?*'
    name = "".join("_" if ch in bad else ch for ch in name)
    name = name.rstrip(" .")
    if not name:
        return ""
    # Reserved device names, case-insensitive, with or without an extension.
    stem = name.split(".")[0].strip().upper()
    if stem in _WINDOWS_RESERVED:
        name = "_" + name
    if len(name) > max_len:
        name = name[:max_len].rstrip()
    return name


def _chromium_prefs_dirs():
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        roots = []
        if local:
            roots += [
                os.path.join(local, "Microsoft", "Edge", "User Data"),
                os.path.join(local, "Google", "Chrome", "User Data"),
                os.path.join(local, "BraveSoftware", "Brave-Browser", "User Data"),
                os.path.join(local, "Vivaldi", "User Data"),
                os.path.join(local, "Chromium", "User Data"),
            ]
    elif sys.platform == "darwin":
        roots = [
            os.path.join(home, "Library", "Application Support", "Microsoft Edge"),
            os.path.join(home, "Library", "Application Support", "Google", "Chrome"),
            os.path.join(home, "Library", "Application Support", "BraveSoftware", "Brave-Browser"),
            os.path.join(home, "Library", "Application Support", "Chromium"),
        ]
    else:
        cfg = os.environ.get("XDG_CONFIG_HOME", os.path.join(home, ".config"))
        roots = [
            os.path.join(cfg, "microsoft-edge"),
            os.path.join(cfg, "google-chrome"),
            os.path.join(cfg, "BraveSoftware", "Brave-Browser"),
            os.path.join(cfg, "chromium"),
            os.path.join(cfg, "vivaldi"),
        ]
    return roots


def _resolve_dir(path):
    if not path:
        return None
    path = os.path.expanduser(path.strip())
    if os.path.isdir(path):
        return os.path.abspath(path)
    return None


def resolve_download_dir():
    """Where the user's browser actually saves files.

    Order: browser preference -> OS convention -> ~/Downloads.
    Never hardcode a drive letter; it changes per machine.
    """
    # 1. Chromium-family Preferences (every profile, not just "Default")
    for root in _chromium_prefs_dirs():
        if not os.path.isdir(root):
            continue
        try:
            profiles = [d for d in os.listdir(root)
                        if d == "Default" or d.startswith("Profile ")]
        except OSError:
            continue
        for prof in profiles:
            prefs = os.path.join(root, prof, "Preferences")
            if not os.path.isfile(prefs):
                continue
            try:
                with open(prefs, "r", encoding="utf-8", errors="replace") as fh:
                    data = json.load(fh)
            except Exception:
                continue
            save = data.get("savefile") or {}
            dl = data.get("download") or {}
            for cand in (save.get("default_directory"), dl.get("default_directory")):
                got = _resolve_dir(cand)
                if got:
                    return got

    # 2. Firefox prefs.js
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        ff_root = os.path.join(os.environ.get("APPDATA", ""), "Mozilla", "Firefox", "Profiles")
    elif sys.platform == "darwin":
        ff_root = os.path.join(home, "Library", "Application Support", "Firefox", "Profiles")
    else:
        ff_root = os.path.join(home, ".mozilla", "firefox", "Profiles")
    if os.path.isdir(ff_root):
        for prof in os.listdir(ff_root):
            prefs = os.path.join(ff_root, prof, "prefs.js")
            if not os.path.isfile(prefs):
                continue
            try:
                with open(prefs, "r", encoding="utf-8", errors="replace") as fh:
                    js = fh.read()
            except OSError:
                continue
            if re.search(r'user_pref\("browser\.download\.useDownloadDir",\s*false\)', js):
                continue
            m = re.search(r'user_pref\("browser\.download\.dir",\s*"((?:[^"\\]|\\.)*)"\)', js)
            if m:
                got = _resolve_dir(m.group(1).replace("\\\\", "\\"))
                if got:
                    return got

    # 3. OS convention
    if sys.platform == "win32":
        known = os.path.join(os.environ.get("USERPROFILE", home), "Downloads")
    elif sys.platform == "darwin":
        known = os.path.join(home, "Downloads")
    else:
        xdg = os.path.join(os.environ.get("XDG_CONFIG_HOME",
                                          os.path.join(home, ".config")), "user-dirs.dirs")
        known = None
        if os.path.isfile(xdg):
            try:
                with open(xdg, "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        m = re.match(r'XDG_DOWNLOAD_DIR\s*=\s*"(.*)"', line)
                        if m:
                            known = _resolve_dir(m.group(1).replace("$HOME", home))
                            break
            except OSError:
                known = None
        if not known:
            known = os.path.join(home, "Downloads")
    got = _resolve_dir(known)
    if got:
        return got

    # 4. Last resort: create ~/Downloads
    fallback = os.path.join(home, "Downloads")
    try:
        os.makedirs(fallback, exist_ok=True)
        return os.path.abspath(fallback)
    except OSError:
        return os.path.abspath(os.getcwd())


def ensure_dir(path):
    os.makedirs(path, exist_ok=True)
    return path


# --------------------------------------------------------------- bilibili ---


_BUVID = {"value": "", "ts": 0}


def get_buvid3(force=False):
    """Fetch a valid buvid3 cookie.

    This is the single most important non-obvious fact about the Bilibili API:
    a request with a User-Agent but WITHOUT buvid3 returns HTTP 412 with an
    HTML error page. A made-up buvid3 string works too; the server only
    checks the shape. Verified 2026-11.
    """
    if not force and _BUVID["value"] and time.time() - _BUVID["ts"] < 3600:
        return _BUVID["value"]
    data = http_json(
        "https://api.bilibili.com/x/frontend/finger/spi",
        headers={"Referer": "https://www.bilibili.com/"},
        retries=2,
    )
    if data and data.get("code") == 0:
        b3 = (data.get("data") or {}).get("b_3")
        if b3:
            _BUVID["value"] = b3
            _BUVID["ts"] = time.time()
            return b3
    fallback = "AAAAAAAAAAAAAAAAAAAAAAAAinfoc"
    _BUVID["value"] = fallback
    _BUVID["ts"] = time.time()
    return fallback


def bili_headers(extra=None):
    """Headers for api.bilibili.com.

    Two counter-intuitive facts, both measured 2026-11:

    1. A `buvid3` cookie is REQUIRED. Without it the API answers HTTP 412 with
       an HTML error page. A User-Agent alone is not enough.
    2. Do NOT send a `Referer` to api.bilibili.com. With one, a correct
       buvid3 still gets 412; without it, the same request returns 200.
       (The CDN that serves the media wants a Referer; the JSON API must not
       have one. Verified: UA+Cookie -> 200, UA+Referer+Cookie -> 412.)

    The Referer still belongs on the media download, not on the API call.
    """
    hdrs = {
        "User-Agent": UA,
        "Cookie": "buvid3=%s" % get_buvid3(),
    }
    if extra:
        hdrs.update(extra)
    return hdrs


def bili_json(url, retries=3):
    """GET a Bilibili JSON endpoint, self-healing on the 412 rate limit.

    412 is rate-related and intermittent: the same URL with the same cookie
    can return 200 ten times and 412 on the eleventh. The cure is a fresh
    buvid3, not a wait. Verified 2026-11.
    """
    last = None
    for attempt in range(retries):
        data = http_json(url, headers=bili_headers(), timeout=25, retries=0)
        if data is not None and data.get("code") == 0:
            return data
        last = data
        if data is None:
            # could not even parse -> most likely a 412 page, refresh the cookie
            get_buvid3(force=True)
        else:
            # a structured error (code != 0) is a real API answer, do not retry
            return data
        time.sleep(0.4 * (attempt + 1))
    return last


# --------------------------------------------------------------- network ----


def local_proxy_candidates():
    """Common local proxy ports seen on Chinese desktops, as (url, scheme)."""
    pairs = [
        (7890, "http"), (7891, "http"), (7892, "http"), (7897, "http"),
        (1080, "socks"), (1081, "socks"), (1086, "socks"),
        (10808, "http"), (10809, "socks"), (7898, "http"),
        (8888, "http"), (8889, "http"), (20171, "socks"), (33210, "socks"),
        (4780, "http"), (6152, "http"), (6153, "http"), (1087, "socks"),
    ]
    out = []
    for port, scheme in pairs:
        out.append(("%s://127.0.0.1:%d" % (scheme, port), scheme))
    return out


def redact_proxy_url(value):
    """Return a log-safe proxy endpoint without credentials, paths, or tokens."""
    if not value:
        return ""
    try:
        candidate = value if "://" in value else "http://" + value
        parsed = urllib.parse.urlsplit(candidate)
        host = parsed.hostname
        if not host:
            return "<configured proxy>"
        if ":" in host and not host.startswith("["):
            host = "[%s]" % host
        port = parsed.port
        return "%s://%s%s" % (parsed.scheme.lower(), host,
                               (":%d" % port) if port is not None else "")
    except (TypeError, ValueError):
        return "<configured proxy>"


def discover_proxies():
    """Proxies configured for this machine, most explicit first.

    Returns list of (url, source). Does NOT verify reachability.
    """
    found = []

    for var in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
                "HTTP_PROXY", "http_proxy"):
        val = os.environ.get(var)
        if val:
            url = val if "://" in val else "http://" + val
            found.append((url, "env:%s" % var))

    if sys.platform == "win32":
        try:
            import winreg  # noqa: PLC0415
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
            enable, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            if enable and server:
                host = server.split(";")[0]
                if ":" not in host:
                    host += ":8080"
                found.append(("http://" + host, "winreg:Internet Settings"))
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            out = subprocess.run(["scutil", "--proxy"], capture_output=True,
                                 text=True, timeout=10)
            host = port = None
            for line in (out.stdout or "").splitlines():
                m = re.search(r"HTTPProxy\s*:\s*(\S+)", line)
                if m:
                    host = m.group(1)
                m = re.search(r"HTTPPort\s*:\s*(\d+)", line)
                if m:
                    port = m.group(1)
            if host and port:
                found.append(("http://%s:%s" % (host, port), "scutil:--proxy"))
        except Exception:
            pass
    else:
        try:
            out = subprocess.run(
                ["gsettings", "get", "org.gnome.system.proxy.http", "host"],
                capture_output=True, text=True, timeout=10)
            host = (out.stdout or "").strip().strip("'")
            out2 = subprocess.run(
                ["gsettings", "get", "org.gnome.system.proxy.http", "port"],
                capture_output=True, text=True, timeout=10)
            port = (out2.stdout or "").strip().strip("'")
            if host and port and host != "''":
                found.append(("http://%s:%s" % (host, port), "gsettings:gnome"))
        except Exception:
            pass

    seen = set()
    unique = []
    for url, src in found:
        if url not in seen:
            seen.add(url)
            unique.append((url, src))
    return unique


def port_open(host, port, timeout=0.35):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def tls_probe(host, port=443, timeout=6.0, server_hostname=None):
    """Three-layer reachability verdict for a host.

    Returns dict:
        dns      bool  - hostname resolves
        tcp      bool  - TCP connect succeeds
        tls      bool  - TLS handshake completes
        ips      list  - resolved addresses
        verdict  str   - one of ok / dns_fail / tcp_blocked / tls_blocked
        detail   str
    """
    res = {"host": host, "dns": False, "tcp": False, "tls": False,
           "ips": [], "verdict": "dns_fail", "detail": ""}
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        res["ips"] = sorted({i[4][0] for i in infos})
        res["dns"] = True
    except Exception as e:  # noqa: BLE001
        res["detail"] = "dns: %s" % str(e)[:80]
        return res

    try:
        with socket.create_connection((host, port), timeout=timeout):
            res["tcp"] = True
    except Exception as e:  # noqa: BLE001
        res["detail"] = "tcp: %s" % str(e)[:80]
        res["verdict"] = "tcp_blocked"
        return res

    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=server_hostname or host) as ssock:
                res["tls"] = True
        res["verdict"] = "ok"
    except Exception as e:  # noqa: BLE001
        res["detail"] = "tls: %s" % str(e)[:80]
        res["verdict"] = "tls_blocked"
    return res


def proxy_works(proxy, host="www.youtube.com", path="/", timeout=8.0):
    """Does this proxy actually reach `host+path`? Uses the proxy for a real TLS GET."""
    try:
        opener, hdrs = _opener({"Referer": "https://%s/" % host}, proxy)
        req = urllib.request.Request("https://%s%s" % (host, path), headers=hdrs)
        with opener.open(req, timeout=timeout) as resp:
            return resp.status < 400
    except Exception:
        return False


def http_reachable(url, timeout=8.0, proxy=None):
    """Real HTTPS GET. Returns (reachable, status_or_error).

    TLS success is NOT reachability: on a filtered network the handshake can
    complete while the request itself is reset (verified: pypi.org root
    returned 200 while /simple/ was reset). Only a real GET proves the path.

    A 4xx still counts as reachable -- the server answered, which is exactly
    what we want to know. Only transport-level failures mean "blocked".
    """
    try:
        opener, hdrs = _opener(None, proxy)
        req = urllib.request.Request(url, headers=hdrs)
        with opener.open(req, timeout=timeout) as resp:
            resp.read(2048)
            return True, str(resp.status)
    except urllib.error.HTTPError as e:
        return True, "HTTP %s" % e.code
    except Exception as e:  # noqa: BLE001
        return False, "%s: %s" % (type(e).__name__, str(e)[:80])


def proxy_is_http_proxy(proxy, timeout=4.0):
    """Is this an actual HTTP/SOCKS proxy? An open port is not enough.

    Sends a CONNECT for a neutral host and requires a 200 response. Local dev
    servers (Jupyter, code-server) often listen on proxy-ish ports such as
    8888 and answer 404 to everything -- those are not proxies.
    """
    if proxy.startswith("socks"):
        hostport = proxy.split("//", 1)[1]
        host, _, port = hostport.partition(":")
        try:
            with socket.create_connection((host, int(port or 1080)), timeout=timeout):
                return True
        except Exception:
            return False
    hostport = proxy.split("//", 1)[1].split("/")[0]
    host, _, port = hostport.partition(":")
    try:
        with socket.create_connection((host, int(port or 8080)), timeout=timeout) as sock:
            sock.settimeout(timeout)
            req = ("CONNECT www.youtube.com:443 HTTP/1.1\r\n"
                   "Host: www.youtube.com:443\r\n\r\n")
            sock.sendall(req.encode())
            head = sock.recv(64).decode("latin-1", "replace")
            return head.startswith("HTTP/") and " 200" in head[:20]
    except Exception:
        return False
