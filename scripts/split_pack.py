"""Split a payload into delivery-sized parts and generate safe join scripts.

The delivery channel's size limit is environment-specific. DEFAULT_SIZE is a
convenience, not a guaranteed limit: measure it in the target environment.
Generated shell/PowerShell scripts quote part names, refuse overwrites, and
verify the reconstructed byte count.
"""

import argparse
import hashlib
import os
import shlex
import shutil
import sys
import zipfile

DEFAULT_SIZE = 58000000  # bytes; convenience default only


def human(n):
    return "%.1f MB" % (n / 1048576.0)


def _is_within(path, parent):
    try:
        return os.path.commonpath((os.path.realpath(path), os.path.realpath(parent))) == os.path.realpath(parent)
    except (OSError, ValueError):
        return False


def build_zip(indir, outdir):
    """Create a ZIP without following symlinks or archiving its own output."""
    source = os.path.realpath(indir)
    os.makedirs(outdir, exist_ok=True)
    base = os.path.basename(os.path.normpath(source)) or "archive"
    zp = os.path.join(outdir, base + ".zip")
    zip_real = os.path.realpath(zp)
    out_real = os.path.realpath(outdir)
    exclude_outdir = out_real != source and _is_within(out_real, source)

    # xb is important: never truncate a pre-existing user archive.
    raw = open(zp, "xb")
    try:
        with raw:
            with zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_STORED) as zf:
                for root, dirs, files in os.walk(source, followlinks=False):
                    dirs[:] = [name for name in dirs
                               if not os.path.islink(os.path.join(root, name))
                               and not (exclude_outdir and _is_within(
                                   os.path.join(root, name), out_real))]
                    for name in sorted(files):
                        full = os.path.join(root, name)
                        if os.path.islink(full) or os.path.realpath(full) == zip_real:
                            continue
                        if os.path.isfile(full):
                            rel = os.path.relpath(full, os.path.dirname(source))
                            zf.write(full, rel)
    except Exception:
        try:
            os.remove(zp)
        except OSError:
            pass
        raise
    return zp


def split_file(path, outdir, size):
    """Split path into <name>.partN without overwriting existing files."""
    if not isinstance(size, int) or size <= 0:
        raise ValueError("part size must be a positive integer")
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    total_size = os.path.getsize(path)
    if total_size <= 0:
        raise ValueError("cannot split an empty file")

    os.makedirs(outdir, exist_ok=True)
    stem = os.path.basename(path)
    part_count = (total_size + size - 1) // size
    expected = [os.path.join(outdir, "%s.part%d" % (stem, i)) for i in range(part_count)]
    for target in expected:
        if os.path.lexists(target):
            raise FileExistsError("refusing to overwrite existing part: %s" % target)

    parts = []
    try:
        with open(path, "rb") as src:
            index = 0
            while True:
                target = os.path.join(outdir, "%s.part%d" % (stem, index))
                with open(target, "xb") as dst:
                    parts.append(target)
                    remaining = size
                    while remaining:
                        chunk = src.read(min(262144, remaining))
                        if not chunk:
                            break
                        dst.write(chunk)
                        remaining -= len(chunk)
                written = os.path.getsize(target)
                if written == 0:
                    os.remove(target)
                    parts.remove(target)
                    break
                index += 1
                if written < size:
                    break
        actual = sum(os.path.getsize(part) for part in parts)
        if actual != total_size:
            raise OSError("source changed during split: read %d of %d bytes" % (actual, total_size))
        if not parts:
            raise ValueError("no data was read from the source file")
        return parts
    except Exception:
        for part in parts:
            try:
                os.remove(part)
            except OSError:
                pass
        raise


def _ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def _portable_helper_stem(name):
    invalid = '<>:"/\\|?*'
    cleaned = "".join("_" if ch in invalid or ord(ch) < 32 else ch for ch in name)
    cleaned = cleaned.rstrip(" .")[:80].rstrip(" .") or "archive"
    reserved = {"CON", "PRN", "AUX", "NUL"}
    reserved.update("COM%d" % n for n in range(1, 10))
    reserved.update("LPT%d" % n for n in range(1, 10))
    if cleaned.split(".", 1)[0].upper() in reserved:
        cleaned = "_" + cleaned
    return cleaned


def _powershell_joiner(parts, out_name, total_size):
    quoted = ",\n    ".join(_ps_quote(p) for p in parts)
    return "\n".join([
        "$ErrorActionPreference = 'Stop'",
        "$parts = @(\n    " + quoted + "\n)",
        "$output = " + _ps_quote(out_name),
        "$expectedSize = " + str(int(total_size)),
        "if ([System.IO.File]::Exists($output)) { throw ('Refusing to overwrite existing output: {0}' -f $output) }",
        "$destination = $null",
        "$createdOutput = $false",
        "try {",
        "    $destination = [System.IO.File]::Open($output, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)",
        "    $createdOutput = $true",
        "    foreach ($part in $parts) {",
        "        $source = [System.IO.File]::OpenRead($part)",
        "        try { $source.CopyTo($destination) } finally { $source.Dispose() }",
        "    }",
        "    $destination.Flush()",
        "} catch {",
        "    if ($destination -ne $null) { $destination.Dispose(); $destination = $null }",
        "    if ($createdOutput -and [System.IO.File]::Exists($output)) { [System.IO.File]::Delete($output) }",
        "    throw",
        "} finally { if ($destination -ne $null) { $destination.Dispose() } }",
        "$actualSize = (Get-Item -LiteralPath $output).Length",
        "if ($actualSize -ne $expectedSize) { [System.IO.File]::Delete($output); throw ('Size mismatch: got {0}, expected {1}' -f $actualSize, $expectedSize) }",
        "Write-Output ('Merged {0} bytes into {1}' -f $actualSize, $output)",
        "",
    ])



def write_scripts(outdir, parts, total_size):
    """Generate an atomic POSIX joiner and a Windows PowerShell joiner/launcher."""
    if not parts:
        raise ValueError("cannot create join scripts without at least one part")
    names = [os.path.basename(part) for part in parts]
    if any(not name for name in names):
        raise ValueError("part filenames must not be empty")
    stem = names[0].rsplit(".part", 1)[0]
    helper_stem = _portable_helper_stem(stem)
    out_name = stem
    sh_path = os.path.join(outdir, "合并-%s.sh" % helper_stem)
    bat_path = os.path.join(outdir, "合并-%s.bat" % helper_stem)
    ps_content = _powershell_joiner(names, out_name, total_size)
    digest = hashlib.sha256(ps_content.encode("utf-8")).hexdigest()[:16]
    ps_name = "merge_parts_%s.ps1" % digest
    ps_path = os.path.join(outdir, ps_name)
    py_path = os.path.join(outdir, "合并-%s.py" % helper_stem)

    for target in (bat_path, sh_path, ps_path, py_path):
        if os.path.lexists(target):
            raise FileExistsError("refusing to overwrite existing join script: %s" % target)

    quoted_names = " \\\n    ".join(shlex.quote("./" + name) for name in names)
    sh = [
        "#!/bin/sh",
        "# Merge %d parts" % len(parts),
        'cd "$(dirname "$0")" || exit 1',
        "",
        "OUT=./%s" % shlex.quote(out_name),
        'if [ -e "$OUT" ] || [ -L "$OUT" ]; then',
        '  echo "Refusing to overwrite existing output: $OUT" >&2',
        "  exit 1",
        "fi",
        'TMP=$(mktemp "${OUT}.tmp.XXXXXX") || exit 1',
        'cleanup() { rm -f "$TMP"; }',
        'trap cleanup EXIT',
        "trap 'exit 1' HUP INT TERM",
        'echo "[1/2] Merging parts..."',
        "cat " + quoted_names + ' > "$TMP" || { echo "Merge failed" >&2; exit 1; }',
        "",
        'echo "[2/2] Verifying size..."',
        "SZ=$(wc -c < \"$TMP\" | tr -d ' ')",
        'if [ "$SZ" != "%d" ]; then' % int(total_size),
        '  echo "Size mismatch: got $SZ bytes, expected %d bytes" >&2' % int(total_size),
        "  exit 1",
        "fi",
        'if ! ln "$TMP" "$OUT"; then',
        '  echo "Refusing to overwrite existing output: $OUT" >&2',
        "  exit 1",
        "fi",
        'rm "$TMP"',
        'trap - EXIT HUP INT TERM',
        'echo "Complete: $OUT ($SZ bytes)"',
        "",
    ]
    bat = [
        "@echo off",
        "setlocal DisableDelayedExpansion",
        'cd /d "%~dp0"',
        f'powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "%~dp0{ps_name}"',
        "if errorlevel 1 (",
        "  echo Merge failed. See the PowerShell error above.",
        "  pause",
        "  exit /b 1",
        ")",
        "echo.",
        "pause",
        "",
    ]
    created = []
    try:
        with open(ps_path, "x", encoding="utf-8-sig", newline="\r\n") as fh:
            created.append(ps_path)
            fh.write(ps_content)
        with open(sh_path, "x", encoding="utf-8", newline="\n") as fh:
            created.append(sh_path)
            fh.write("\n".join(sh))
        with open(bat_path, "x", encoding="utf-8-sig", newline="\r\n") as fh:
            created.append(bat_path)
            fh.write("\n".join(bat))
        # Ship the real merge_parts.py next to the parts, with the target
        # stem substituted. Copying a reviewed source file beats generating
        # one from an embedded string: the delivered script can be read and
        # audited exactly as it is in the repository.
        template_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "merge_parts.py")
        with open(template_path, "r", encoding="utf-8") as src_fh:
            template = src_fh.read()
        with open(py_path, "x", encoding="utf-8", newline="\n") as fh:
            created.append(py_path)
            fh.write(template.replace("{stem}", helper_stem))
        for script in (sh_path, py_path):
            try:
                os.chmod(script, 0o755)
            except OSError:
                pass
    except Exception:
        for target in created:
            try:
                os.remove(target)
            except OSError:
                pass
        raise
    return bat_path, sh_path, ps_path, py_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--indir", default="", help="directory to package")
    ap.add_argument("--file", default="", help="single file to split")
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--size", type=int, default=DEFAULT_SIZE)
    ap.add_argument("--make-zip", action="store_true",
                    help="zip the directory first (use ZIP_STORED: audio is already compressed)")
    args = ap.parse_args()
    if args.size <= 0:
        print("FAIL|size must be a positive integer")
        return 1
    try:
        os.makedirs(args.outdir, exist_ok=True)
        if args.indir:
            if not os.path.isdir(args.indir):
                print("FAIL|indir not found|%s" % args.indir)
                return 1
            target = build_zip(args.indir, args.outdir) if args.make_zip else None
            if target is None:
                made = []
                for name in sorted(os.listdir(args.indir)):
                    src = os.path.join(args.indir, name)
                    if os.path.islink(src) or not os.path.isfile(src):
                        continue
                    dst = os.path.join(args.outdir, name)
                    if os.path.lexists(dst):
                        raise FileExistsError("refusing to overwrite existing file: %s" % dst)
                    shutil.copy2(src, dst)
                    made.append(dst)
                print("OK|copied|%d files|%s" % (len(made), args.outdir))
                return 0
        elif args.file:
            if not os.path.isfile(args.file):
                print("FAIL|file not found|%s" % args.file)
                return 1
            target = args.file
        else:
            print("FAIL|nothing to do|pass --indir or --file")
            return 1
        total = os.path.getsize(target)
        parts = split_file(target, args.outdir, args.size)
        bat, sh, ps1, py = write_scripts(args.outdir, parts, total)
        print("OK|split|%s|%s|%d parts|%s" % (os.path.basename(target), human(total), len(parts), args.outdir))
        print("SCRIPTS|%s|%s|%s|%s" % (bat, sh, ps1, py))
        return 0
    except (OSError, ValueError) as exc:
        print("FAIL|%s|%s" % (type(exc).__name__, str(exc)))
        return 1


if __name__ == "__main__":
    sys.exit(main())
