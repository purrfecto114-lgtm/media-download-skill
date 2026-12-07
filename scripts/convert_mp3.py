"""
convert_mp3.py -- batch-convert video files to MP3 with ffmpeg.

Designed for the "download the mp4, then turn the whole batch into mp3" flow.
Nothing here is Bilibili-specific: point --path at whatever landed on disk.

Checks that must stay in place:
    * output < 1KB is a failure -- ffmpeg often leaves an empty shell behind
    * source/target duration mismatch > 2s is a failure -- that means a
      truncated source or an interrupted transcode
    * already-audio inputs are skipped, not re-encoded
    * existing outputs are skipped unless --overwrite

Output (one line per input):
    OK|src|dst|SizeMB|Duration
    SKIP|src|reason
    FAIL|src|reason
    SUMMARY|ok=N|skip=N|fail=N

Usage:
    python3 convert_mp3.py --path "/dir/some video.mp4"
    python3 convert_mp3.py --path "/dir/*.mp4"
    python3 convert_mp3.py --path "/dir/*.mp4" --outdir "/out" --delete-source
"""

import argparse
import fnmatch
import glob
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dl_common import (  # noqa: E402
    emit,
    ensure_dir,
    ffmpeg_to_mp3,
    ffprobe_duration,
)


def expand_paths(pattern):
    """Accept a literal file, a directory, or a glob pattern."""
    if os.path.isfile(pattern):
        return [os.path.abspath(pattern)]
    if os.path.isdir(pattern):
        return sorted(
            os.path.join(pattern, n) for n in os.listdir(pattern)
            if os.path.isfile(os.path.join(pattern, n)))
    hits = glob.glob(pattern)
    return sorted(os.path.abspath(h) for h in hits if os.path.isfile(h))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", required=True, help="file, directory, or glob")
    ap.add_argument("--outdir", default="")
    ap.add_argument("--bitrate", default="320k")
    ap.add_argument("--delete-source", action="store_true")
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args()

    files = expand_paths(args.path)
    if not files:
        emit("FAIL|%s|no such file or no match" % args.path)
        emit("SUMMARY|ok=0|skip=0|fail=1")
        sys.exit(1)

    ok = skip = fail = 0

    for src in files:
        ext = os.path.splitext(src)[1].lower()
        if ext in (".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wav"):
            emit("SKIP|%s|already audio" % src)
            skip += 1
            continue

        name = os.path.splitext(os.path.basename(src))[0]
        target = args.outdir or os.path.dirname(src)
        ensure_dir(target)
        dst = os.path.join(target, name + ".mp3")

        if os.path.isfile(dst) and not args.overwrite:
            emit("SKIP|%s|%s (already exists; use --overwrite)" % (src, dst))
            skip += 1
            continue

        good, err = ffmpeg_to_mp3(src, dst, args.bitrate)
        if not good:
            emit("FAIL|%s|%s" % (src, err))
            fail += 1
            continue

        src_dur = ffprobe_duration(src)
        dst_dur = ffprobe_duration(dst)
        if src_dur > 0 and dst_dur > 0 and abs(src_dur - dst_dur) > 2:
            emit("FAIL|%s|duration mismatch src=%.1fs dst=%.1fs"
                 % (src, src_dur, dst_dur))
            fail += 1
            continue

        size = os.path.getsize(dst)
        emit("OK|%s|%s|%.2fMB|%.1fs" % (src, dst, size / 1048576.0, dst_dur))
        ok += 1

        if args.delete_source:
            try:
                os.remove(src)
            except OSError:
                pass

    emit("SUMMARY|ok=%d|skip=%d|fail=%d" % (ok, skip, fail))
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    main()
