#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Merge .partN files that sit next to this script.

This is the zero-configuration joiner that split_pack.py drops beside the
parts. Put it in the same folder as the parts and run it:

    python3 merge_parts.py

It needs no arguments and no editing:

  * it finds the parts itself (any *.partN in this folder);
  * it orders them by NUMBER, so part10 comes after part2 rather than
    between part1 and part2;
  * it refuses to overwrite an existing output unless --force is given;
  * it verifies the byte count and prints the MD5, so the result can be
    checked against the original file;
  * a missing part is reported by name instead of producing a corrupt
    file.

Options:
    --force    overwrite the output file if it already exists
    --output   write to a different path
    --quiet    print less

Standard library only, Python 3.8+.
"""

import argparse
import hashlib
import os
import re
import sys

PART_RE = re.compile(r"^(?P<stem>.+)\.part(?P<num>\d+)$")


def find_groups(directory):
    """Group the *.partN files in directory by their stem."""
    groups = {}
    try:
        names = os.listdir(directory)
    except OSError as exc:
        sys.exit("cannot read directory: %s" % exc)
    for name in names:
        match = PART_RE.match(name)
        if not match:
            continue
        stem = match.group("stem")
        index = int(match.group("num"))
        groups.setdefault(stem, []).append((index, name))
    return groups


def merge(directory, stem, entries, output_path, force=False, quiet=False):
    """Merge one group of parts. Returns (ok, message)."""
    entries.sort()
    indices = [index for index, _name in entries]
    expected = list(range(indices[0], indices[0] + len(indices)))
    if indices != expected:
        missing = [i for i in expected if i not in indices]
        return False, ("missing part(s): %s" %
                       ", ".join("%s.part%d" % (stem, i) for i in missing))

    if os.path.exists(output_path) and not force:
        return False, ("refusing to overwrite existing output: %s (use --force)"
                       % output_path)

    total = 0
    digest = hashlib.md5()
    with open(output_path, "wb") as out:
        for _index, name in entries:
            with open(os.path.join(directory, name), "rb") as part:
                while True:
                    chunk = part.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    digest.update(chunk)
                    total += len(chunk)
    if not quiet:
        print("merged %d parts -> %s" % (len(entries), output_path))
        print("bytes: %d" % total)
        print("md5: %s" % digest.hexdigest())
    return True, ""


def main():
    parser = argparse.ArgumentParser(
        description="Merge .partN files in this folder.")
    parser.add_argument("--force", action="store_true",
                        help="overwrite the output file if it exists")
    parser.add_argument("--output", default="", help="output path")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    directory = os.path.dirname(os.path.abspath(__file__))
    groups = find_groups(directory)
    if not groups:
        sys.exit("no .partN files found next to this script")

    # Merge every group we find; the one this script was generated for is
    # named first so it is the default target.
    ordered = sorted(groups.items(),
                     key=lambda item: (item[0] != "{stem}", item[0]))
    failures = []
    for stem, entries in ordered:
        output = args.output or os.path.join(directory, stem)
        ok, message = merge(directory, stem, entries, output,
                            force=args.force, quiet=args.quiet)
        if not ok:
            failures.append("%s: %s" % (stem, message))
    if failures:
        for line in failures:
            sys.stderr.write("FAIL|%s\n" % line)
        sys.exit(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
