"""env_check.py -- Stage 0: identify the RUNTIME before touching any source.

Scope: this script is deliberately environment-agnostic. The skill is meant
to be installed into many agent runtimes (Claude Code, Cursor, Codex, MCode,
Gemini CLI, ...) on many OSes (Linux, macOS, Windows). Nothing here may
assume a POSIX shell, a "/workspace" tree, a "python3" binary, or a Linux
path separator. The script's job is to REVEAL those things so the calling
agent can use the right command form.

Why this exists
---------------
Every other script in this skill assumes a runtime. When that assumption
is wrong the failure looks like a source problem and sends you down the wrong
path. Observed cases that motivated this script:

  * No ffmpeg: "netease.py --flac" fails at the transcode step but reports
    it as a download failure.
  * Read-only or quota-exhausted output dir: the download succeeds and the
    final os.replace() throws ENOSPC, losing the whole file.
  * The NetEase resolver answers but the media CDN is blocked: probe.py
    prints br=320, the download then stalls at 0 bytes.
  * yt-dlp not installed: a YouTube failure gets misread as bot-check.
  * "python3" missing (common on Windows): the agent's first command dies
    with 'python3: command not found' and it falls back to ad-hoc curl.

So: run this FIRST, once per session, in whatever runtime you are in.

Output (one line per fact, machine-parseable):
    ENV|agent|<runtime-name>|<evidence>
    ENV|os|<platform> <release> <machine>
    ENV|shell|<bash|powershell|cmd|sh>|<evidence>
    ENV|py|<version> <executable>
    ENV|pycmd|<python3|python>|<evidence>
    ENV|tool|<name>|<version|missing>
    ENV|skilldir|<abs path to the skill root>
    ENV|outdir|<path>|<writable|not-writable>|<freeMB>
    ENV|net|<source>|<ok|blocked|unknown>|<detail>
    PLAN|<platform>|<ready-to-paste command template>|<reason>
    SUMMARY|ok=N|warn=N|fail=N

Usage:
    python3 env_check.py
    python3 env_check.py --outdir <dir>
    python3 env_check.py --json

"--json" prints the same facts as a JSON object (recommended when the
calling agent can parse JSON).
"""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dl_common import (  # noqa: E402
    emit,
    find_tool,
    http_reachable,
    resolve_download_dir,
    tls_probe,
)

# Cheap, single-host reachability probes. Deliberately NOT the full netcheck
# matrix: this runs at the start of every session and must stay fast.
# (host, path) -- the path matters: a bare host can 200 while the API path
# is blocked.
PROBES = {
    "netease": ("music-api.gdstudio.xyz", "/api.php?types=search&source=netease&name=x&count=1"),
    "netease_cdn": ("m701.music.126.net", "/"),
    "qq": ("c.y.qq.com", "/soso/fcgi-bin/client_search_cp?format=json&p=1&n=1&w=a"),
    "qq_cdn": ("sjy.stream.qqmusic.qq.com", "/"),
    "bilibili": ("api.bilibili.com", "/x/web-interface/view?bvid=BV1gYNd6dELi"),
    "bilibili_cdn": ("upos-sz-estghw.bilivideo.com", "/"),
    "youtube": ("www.youtube.com", "/"),
}

# Per-source entry script + the arguments that differ per platform.
# (script, extra args, why)
PLANS = {
    "netease": ("netease.py", "--id <id> --label \"<name>\" --outdir \"<dir>\"",
                "320k MP3 / FLAC master, no login"),
    "qq": ("qq.py", "--mid <mid> --label \"<name>\" --outdir \"<dir>\"",
           "free tracks only, 128k MP3"),
    "bilibili": ("bilibili.py", "--bv <BV> --label \"<name>\" --audio --outdir \"<dir>\"",
                 "rare/covers/live; --audio uses the DASH audio track"),
    "youtube": ("youtube.py", "--url \"<url>\" --outdir \"<dir>\"",
                "new/rare releases; needs proxy + cookies"),
}

# Environment variables that identify the hosting agent runtime.
AGENT_MARKERS = [
    ("claude-code", ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "ANTHROPIC_MODEL")),
    ("codex", ("CODEX_SANDBOX", "CODEX_HOME", "CODEX_SANDBOX_NETWORK_DISABLED")),
    ("cursor", ("CURSOR_TRACE_ID", "CURSOR_AGENT", "CURSOR_WORKSPACE")),
    ("mcode-mavis", ("MCODE_REGION", "MCODE_SESSION_ID", "MAVIS_SESSION_ID")),
    ("gemini-cli", ("GEMINI_CLI", "GEMINI_API_KEY")),
    ("aider", ("AIDER_MODEL",)),
    ("continue", ("CONTINUE_",)),
]


# ----------------------------------------------------------------- detect ----


def detect_agent():
    """Identify the agent runtime from env vars, then from the process tree."""
    for name, keys in AGENT_MARKERS:
        for key in keys:
            val = os.environ.get(key)
            if val:
                # Environment markers can be credentials or session tokens.
                # Report presence only; never echo their value into logs.
                return name, "environment marker %s is set" % key
    try:
        pid = os.getppid()
        for _ in range(6):
            if not pid or pid <= 1:
                break
            pname = _proc_name(pid)
            low = (pname or "").lower()
            for agent, needles in (("claude-code", ("claude",)), ("codex", ("codex",)),
                                   ("cursor", ("cursor",)), ("gemini-cli", ("gemini",)),
                                   ("mcode-mavis", ("mcode", "mavis"))):
                if any(n in low for n in needles):
                    return agent, "ancestor process %r" % pname
            pid = _parent_of(pid)
    except Exception:
        pass
    return "unknown", "no agent marker found"


def _proc_name(pid):
    """Short process name for a pid, across Linux / macOS / Windows.

    Portability notes (measured):
      * Linux: /proc/<pid>/comm -- exact, no subprocess needed.
      * macOS/BSD: `ps -p <pid> -o comm=` prints a COMMAND HEADER and the
        full argv, not the bare name. `ps -p <pid> -o comm` (no `=`) prints
        the same. The portable way to get the basename is to ask for
        `command=` and take the first field, then strip a trailing path.
      * Windows: there is no `ps` at all unless MSYS/Git Bash provides one,
        and `tasklist` needs /FI parsing. Best effort only.
    """
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/%d/comm" % pid) as fh:
                return fh.read().strip()
        if sys.platform == "darwin" or sys.platform.startswith("freebsd"):
            out = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                                 capture_output=True, timeout=5)
            line = out.stdout.decode("utf-8", "replace").strip()
            if not line:
                return None
            # BSD prints the full argv; the executable is the first token.
            first = line.split()[0]
            return os.path.basename(first) or None
        # Windows: try tasklist, then MSYS ps as a fallback.
        if sys.platform.startswith("win"):
            out = subprocess.run(
                ["tasklist", "/FI", "PID eq %d" % pid, "/NH"],
                capture_output=True, timeout=8)
            line = out.stdout.decode("utf-8", "replace").strip()
            if line and "No tasks" not in line:
                parts = line.split()
                if len(parts) >= 2:
                    return parts[1]
            return None
        out = subprocess.run(["ps", "-p", str(pid), "-o", "comm="],
                             capture_output=True, timeout=5)
        return out.stdout.decode("utf-8", "replace").strip() or None
    except Exception:
        return None


def _parent_of(pid):
    """Parent pid, across Linux / macOS / Windows.

    BSD/macOS `ps` prints a header row when the value is empty, so take the
    LAST numeric token -- a header line can otherwise be mistaken for a pid.
    """
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/%d/status" % pid) as fh:
                for line in fh:
                    if line.startswith("PPid:"):
                        return int(line.split()[1])
        if sys.platform.startswith("win"):
            return 0
        out = subprocess.run(["ps", "-p", str(pid), "-o", "ppid="],
                             capture_output=True, timeout=5)
        nums = [t for t in out.stdout.decode("utf-8", "replace").split()
                if t.isdigit()]
        return int(nums[-1]) if nums else 0
    except Exception:
        return 0


def detect_shell():
    """Which shell syntax should the calling agent use?"""
    if os.name == "nt":
        comspec = os.environ.get("ComSpec", "")
        if "powershell" in comspec.lower():
            return "powershell", "ComSpec=%s" % comspec
        if "cmd.exe" in comspec.lower():
            return "cmd", "ComSpec=%s" % comspec
        return "bash", "ComSpec=%s (assume POSIX quoting)" % comspec
    sh = os.environ.get("SHELL", "")
    base = os.path.basename(sh).lower()
    if base in ("zsh", "bash", "fish", "sh", "dash", "ksh"):
        return base, "SHELL=%s" % sh
    return "sh", "SHELL=%s (unknown)" % sh


def detect_pycmd():
    """The command token that actually launches THIS interpreter."""
    exe = os.path.basename(sys.executable or "")
    if sys.platform.startswith("win"):
        for cand in ("python", "py -3"):
            if shutil.which(cand.split()[0]):
                return cand, "windows default"
        return exe or "python", "sys.executable fallback"
    for cand in ("python3", "python"):
        if shutil.which(cand):
            return cand, "found on PATH"
    return exe or "python3", "sys.executable fallback"


def tool_version(name, args):
    path = find_tool(name)
    if not path:
        return None, None
    try:
        out = subprocess.run([path] + list(args), capture_output=True, timeout=12)
        text = (out.stdout or out.stderr or b"").decode("utf-8", "replace").strip()
        return path, (text.splitlines()[0][:80] if text else "?")
    except Exception:
        return path, "?"


def probe(host, path):
    """TLS first, then HTTP. Blocked == TLS failed.

    Two bugs lived here and both of them made the probe useless:

      * tls_probe() returns a DICT, not a bool. A dict is always truthy, so
        "if not tls" was never true and a TLS-blocked host was never
        reported as blocked -- it fell through to the HTTP check.
      * http_reachable() returns a TUPLE (reachable, detail). Assigning it to
        a single name made that name truthy even when reachable was False,
        so the "unknown" branch was unreachable too.

    Net effect before the fix: every source came back "ok", including
    www.youtube.com on a connection where TLS is reset. The verdict is
    now taken from the dict key and the tuple is unpacked.
    """
    try:
        tls = tls_probe(host, 443, timeout=6.0)
    except Exception:
        tls = {"verdict": "tls_blocked", "detail": "probe raised"}
    if not (tls or {}).get("tls"):
        detail = (tls or {}).get("detail") or "tls handshake failed"
        return "blocked", detail[:80]
    try:
        ok, detail = http_reachable("https://%s%s" % (host, path), timeout=8.0)
    except Exception as exc:
        ok, detail = False, "%s: %s" % (type(exc).__name__, str(exc)[:60])
    if ok:
        # Keep the status code visible. A source whose endpoint answers
        # "HTTP 503" is reachable but broken -- the resolver in particular
        # returns 503 while the official API still works, and hiding that
        # made the agent believe it had a working 320k master.
        return "ok", ("http reachable" if str(detail) in ("HTTP 200", "200")
                      else "http %s" % detail)
    return "unknown", str(detail)[:80]


# ------------------------------------------------------------------- main ----


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", default="", help="output dir to test (default: resolved download dir)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    facts = []
    warns = []

    agent, agent_ev = detect_agent()
    facts.append(("agent", "%s|%s" % (agent, agent_ev)))
    facts.append(("os", "%s %s %s" % (platform.system(), platform.release(), platform.machine())))

    shell, shell_ev = detect_shell()
    facts.append(("shell", "%s|%s" % (shell, shell_ev)))

    facts.append(("py", "%s %s" % (platform.python_version(), sys.executable)))
    pycmd, py_ev = detect_pycmd()
    facts.append(("pycmd", "%s|%s" % (pycmd, py_ev)))

    tool_state = {}
    for name, targs in (("ffmpeg", ("-version",)), ("ffprobe", ("-version",)),
                        ("yt-dlp", ("--version",))):
        path, ver = tool_version(name, targs)
        if path:
            tool_state[name] = ver
            facts.append(("tool", "%s|%s" % (name, ver)))
        else:
            tool_state[name] = None
            facts.append(("tool", "%s|missing" % name))
            warns.append(name)

    # Skill root = parent of the scripts/ dir this file lives in. The calling
    # agent must use THIS path, never a hardcoded "/workspace/...".
    skill_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    facts.append(("skilldir", skill_dir))

    outdir = args.outdir or resolve_download_dir() or os.getcwd()
    try:
        os.makedirs(outdir, exist_ok=True)
        probe_file = os.path.join(outdir, ".env_check_write_test")
        with open(probe_file, "w") as fh:
            fh.write("x")
        os.remove(probe_file)
        writable = True
    except Exception:
        writable = False
    try:
        free_mb = int(shutil.disk_usage(outdir).free / (1024 * 1024))
    except Exception:
        free_mb = -1
    if not writable:
        warns.append("outdir")
    if 0 <= free_mb < 500:
        warns.append("disk")
    facts.append(("outdir", "%s|%s|%dMB" % (outdir, "writable" if writable else "not-writable", free_mb)))

    net = {}
    for source, (host, path) in PROBES.items():
        state, detail = probe(host, path)
        net[source] = state
        facts.append(("net", "%s|%s|%s" % (source, state, detail)))

    plan = {}
    for name, (script, extra, why) in PLANS.items():
        primary = name
        if net.get(name) == "ok":
            usable = True
        elif net.get(name + "_cdn") == "ok":
            primary = name + "_cdn"
            usable = True
        else:
            usable = False
        if name == "youtube":
            usable = net.get("youtube") == "ok"
        script_path = os.path.join(skill_dir, "scripts", script)
        if usable:
            cmd = "%s \"%s\" %s" % (pycmd, script_path, extra)
            reason = why
        else:
            cmd = "%s \"%s\" --bv <BV> --label \"<name>\" --audio --outdir \"%s\"" % (
                pycmd, os.path.join(skill_dir, "scripts", "bilibili.py"), outdir)
            reason = "%s unreachable -> fall back to bilibili.py --audio" % primary
        plan[name] = (cmd, reason)

    if not args.json:
        for key, value in facts:
            emit("ENV|%s|%s" % (key, value))
        for name, (cmd, reason) in plan.items():
            emit("PLAN|%s|%s|%s" % (name, cmd, reason))
        emit("SUMMARY|ok=%d|warn=%d|fail=%d" % (len(facts), len(warns), 0 if not warns else 1))
    else:
        print(json.dumps({
            "agent": agent,
            "os": dict(facts).get("os"),
            "shell": shell,
            "python": {"version": platform.python_version(),
                       "executable": sys.executable,
                       "cmd": pycmd},
            "tools": tool_state,
            "skill_dir": skill_dir,
            "outdir": {"path": outdir, "writable": writable, "free_mb": free_mb},
            "net": net,
            "plan": {k: {"cmd": v[0], "reason": v[1]} for k, v in plan.items()},
            "warnings": warns,
        }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
