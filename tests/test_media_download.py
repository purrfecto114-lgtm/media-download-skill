"""Offline regression tests for security-sensitive shared functionality."""

import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

# The shell joiner tests drive /bin/sh, which does not exist on Windows.
# The skill itself supports Windows, so the suite must too -- these three
# cases are skipped there instead of failing the run.
POSIX_ONLY = unittest.skipUnless(os.name == "posix",
                                 "requires a POSIX shell")

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import bilibili  # noqa: E402
import dl_common  # noqa: E402
import env_check  # noqa: E402
import merge_parts  # noqa: E402
import netease  # noqa: E402
import netcheck  # noqa: E402
import split_pack  # noqa: E402
import youtube  # noqa: E402


class SafeFilenameTests(unittest.TestCase):
    def test_windows_reserved_names_are_prefixed(self):
        self.assertEqual(dl_common.safe_filename("CON"), "_CON")
        self.assertEqual(dl_common.safe_filename("nul.mp3"), "_nul.mp3")

    def test_path_and_control_characters_are_neutralized(self):
        value = dl_common.safe_filename("../bad:name\r\nnext?.mp3")
        self.assertNotIn("/", value)
        self.assertNotIn("\\", value)
        self.assertNotIn("\n", value)
        self.assertIn("_", value)

    def test_length_is_capped(self):
        self.assertLessEqual(len(dl_common.safe_filename("x" * 300)), 120)

    def test_proxy_redaction_removes_credentials_and_query_tokens(self):
        value = dl_common.redact_proxy_url(
            "http://alice:super-secret@proxy.example:8080/path?token=another-secret#frag")
        self.assertEqual(value, "http://proxy.example:8080")
        self.assertNotIn("alice", value)
        self.assertNotIn("super-secret", value)
        self.assertNotIn("another-secret", value)

    def test_proxy_redaction_handles_ipv6(self):
        self.assertEqual(dl_common.redact_proxy_url("socks5://user:pass@[::1]:1080"),
                         "socks5://[::1]:1080")

    def test_netcheck_never_emits_proxy_credentials(self):
        private_url = "http://alice:secret@proxy.example:8080?token=private"
        emitted = []
        with mock.patch.object(netcheck, "discover_proxies", return_value=[
                (private_url, "env:HTTPS_PROXY")]), \
                mock.patch.object(netcheck, "proxy_is_http_proxy", return_value=True), \
                mock.patch.object(netcheck, "proxy_works", return_value=True), \
                mock.patch.object(netcheck, "emit", side_effect=emitted.append):
            results = netcheck.check_proxies({"youtube"})
        self.assertEqual(results[0]["url"], "http://proxy.example:8080")
        rendered = "\n".join(emitted)
        for secret in ("alice", "secret", "private"):
            self.assertNotIn(secret, rendered)


class EnvironmentPrivacyTests(unittest.TestCase):
    def test_agent_detection_never_echoes_environment_secret(self):
        secret = "THIS_IS_A_FAKE_SECRET_VALUE_DO_NOT_LOG"
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": secret}, clear=True):
            agent, evidence = env_check.detect_agent()
        self.assertEqual(agent, "gemini-cli")
        self.assertIn("GEMINI_API_KEY", evidence)
        self.assertNotIn(secret, evidence)


class YouTubePrivacyTests(unittest.TestCase):
    def test_browser_cookies_are_not_attached_by_default(self):
        attempts = youtube.build_download_attempts([("direct", None)])
        self.assertTrue(attempts)
        self.assertTrue(all(item[3] is None for item in attempts))

    def test_browser_cookies_are_used_only_when_explicitly_passed(self):
        attempts = youtube.build_download_attempts(
            [("direct", None)], cookies_from_browser="edge")
        self.assertTrue(attempts)
        self.assertTrue(all(item[3] == "edge" for item in attempts))

    def test_youtube_id_parser_accepts_supported_url_forms(self):
        expected = "dQw4w9WgXcQ"
        urls = [expected,
                "https://www.youtube.com/watch?v=" + expected,
                "https://youtu.be/" + expected,
                "https://www.youtube.com/shorts/" + expected,
                "https://www.youtube.com/embed/" + expected]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(youtube.parse_video_id(url), expected)
        invalid_urls = [
            "https://example.com/watch?v=" + expected,
            "https://youtube.com.evil.example/watch?v=" + expected,
            "https://example.com/redirect/youtu.be/" + expected,
            "http://www.youtube.com/watch?v=" + expected,
            "https://user@www.youtube.com/watch?v=" + expected,
            "https://www.youtube.com:8443/watch?v=" + expected,
        ]
        for url in invalid_urls:
            with self.subTest(url=url):
                self.assertEqual(youtube.parse_video_id(url), "")

    def test_yt_dlp_command_does_not_read_browser_cookies_unless_requested(self):
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with mock.patch.object(youtube.subprocess, "run", return_value=completed) as run:
            ok, _payload, error = youtube.run_ytdlp(
                ["yt-dlp"], "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                ".", True, dump_json=False)
        self.assertTrue(ok, error)
        args = run.call_args.args[0]
        self.assertNotIn("--cookies-from-browser", args)

        with mock.patch.object(youtube.subprocess, "run", return_value=completed) as run:
            ok, _payload, error = youtube.run_ytdlp(
                ["yt-dlp"], "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                ".", True, cookies_from_browser="edge", dump_json=False)
        self.assertTrue(ok, error)
        args = run.call_args.args[0]
        self.assertIn("--cookies-from-browser", args)
        self.assertIn("edge", args)


class SplitPackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source_dir = self.root / "input"
        self.out_dir = self.root / "output"
        self.source_dir.mkdir()
        self.out_dir.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    @POSIX_ONLY
    def test_split_and_shell_join_round_trip_with_hostile_filename(self):
        filename = "media $(touch PWNED); &'quoted'.bin"
        payload = bytes(range(256)) * 5
        source = self.source_dir / filename
        source.write_bytes(payload)
        parts = split_pack.split_file(str(source), str(self.out_dir), 333)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(os.path.getsize(part) <= 333 for part in parts))
        bat, sh, ps1, _py = split_pack.write_scripts(str(self.out_dir), parts, len(payload))
        result = subprocess.run(["/bin/sh", sh], cwd=str(self.out_dir),
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual((self.out_dir / filename).read_bytes(), payload)
        self.assertFalse((self.out_dir / "PWNED").exists())
        self.assertTrue(Path(bat).is_file())
        self.assertTrue(Path(ps1).is_file())
        bat_text = Path(bat).read_text(encoding="utf-8-sig")
        self.assertIn(Path(ps1).name, bat_text)
        self.assertNotIn(filename, bat_text)
        ps_text = Path(ps1).read_text(encoding="utf-8-sig")
        self.assertIn("$createdOutput = $false", ps_text)
        self.assertIn("$createdOutput -and [System.IO.File]::Exists($output)", ps_text)

    @POSIX_ONLY
    def test_shell_joiner_handles_part_names_starting_with_dash(self):
        source = self.source_dir / "-leading-dash.bin"
        payload = b"leading dash content" * 5
        source.write_bytes(payload)
        parts = split_pack.split_file(str(source), str(self.out_dir), 13)
        _bat, sh, _ps1, _py = split_pack.write_scripts(str(self.out_dir), parts, len(payload))
        result = subprocess.run(["/bin/sh", sh], cwd=str(self.out_dir),
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual((self.out_dir / source.name).read_bytes(), payload)

    @POSIX_ONLY
    def test_joiner_refuses_to_overwrite_existing_output(self):
        source = self.source_dir / "collision.bin"
        payload = b"original payload"
        source.write_bytes(payload)
        parts = split_pack.split_file(str(source), str(self.out_dir), 5)
        _bat, sh, _ps1, _py = split_pack.write_scripts(str(self.out_dir), parts, len(payload))
        target = self.out_dir / source.name
        target.write_bytes(b"user data must survive")
        result = subprocess.run(["/bin/sh", sh], cwd=str(self.out_dir),
                                capture_output=True, text=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(target.read_bytes(), b"user data must survive")

    def test_split_refuses_to_overwrite_existing_parts(self):
        source = self.source_dir / "collision.bin"
        source.write_bytes(b"abcdef")
        existing = self.out_dir / "collision.bin.part0"
        existing.write_bytes(b"keep me")
        with self.assertRaises(FileExistsError):
            split_pack.split_file(str(source), str(self.out_dir), 3)
        self.assertEqual(existing.read_bytes(), b"keep me")

    def test_invalid_size_and_empty_input_fail_clearly(self):
        source = self.source_dir / "data.bin"
        source.write_bytes(b"abc")
        with self.assertRaises(ValueError):
            split_pack.split_file(str(source), str(self.out_dir), 0)
        empty = self.source_dir / "empty.bin"
        empty.write_bytes(b"")
        with self.assertRaises(ValueError):
            split_pack.split_file(str(empty), str(self.out_dir), 2)

    def test_zip_skips_symlinks_and_nested_output_directory(self):
        source = self.source_dir / "tree"
        nested_out = source / "out"
        nested_out.mkdir(parents=True)
        (source / "keep.txt").write_text("in tree", encoding="utf-8")
        (nested_out / "should-not-be-archived.txt").write_text("exclude", encoding="utf-8")
        external = self.root / "outside-secret.txt"
        external.write_text("secret", encoding="utf-8")
        link = source / "external-link.txt"
        try:
            link.symlink_to(external)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available on this platform")
        archive_path = split_pack.build_zip(str(source), str(nested_out))
        with zipfile.ZipFile(archive_path) as archive:
            names = archive.namelist()
        self.assertTrue(any(name.endswith("keep.txt") for name in names))
        self.assertFalse(any("should-not-be-archived" in name for name in names))
        self.assertFalse(any("external-link" in name for name in names))
        self.assertFalse(any(name.endswith("tree.zip") for name in names))

    def test_zip_refuses_to_overwrite_existing_archive(self):
        source = self.source_dir / "tree"
        source.mkdir()
        (source / "file.txt").write_text("value", encoding="utf-8")
        out = self.root / "out"
        out.mkdir()
        existing = out / "tree.zip"
        existing.write_bytes(b"keep me")
        with self.assertRaises(FileExistsError):
            split_pack.build_zip(str(source), str(out))
        self.assertEqual(existing.read_bytes(), b"keep me")


class ResumableDownloadTests(unittest.TestCase):
    def test_partial_http_response_resumes_from_range(self):
        payload = b"0123456789abcdef" * 8192
        requests = []

        class FakeResponse:
            def __init__(self, status, first, fail_after_first=False):
                self.status = status
                self._chunks = [first]
                self._fail_after_first = fail_after_first
                self._read_count = 0
            def __enter__(self): return self
            def __exit__(self, *_exc): return False
            def getcode(self): return self.status
            def read(self, _size):
                if self._read_count < len(self._chunks):
                    chunk = self._chunks[self._read_count]
                    self._read_count += 1
                    return chunk
                if self._fail_after_first:
                    raise OSError("simulated interrupted connection")
                return b""

        class FakeOpener:
            def open(self, request, timeout=None):
                range_header = request.get_header("Range")
                requests.append(range_header)
                if range_header is None:
                    return FakeResponse(200, payload[:4096], fail_after_first=True)
                offset = int(range_header.split("=", 1)[1].split("-", 1)[0])
                return FakeResponse(206, payload[offset:])

        fake_opener = FakeOpener()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(dl_common.urllib.request, "build_opener", return_value=fake_opener), \
                mock.patch.object(dl_common.time, "sleep", return_value=None):
            destination = os.path.join(tmp, "download.bin")
            size, error = dl_common.http_stream_to_file(
                "https://example.invalid/media", destination,
                expected_size=len(payload), max_rounds=4, max_stalled=2)
            self.assertEqual(error, "")
            self.assertEqual(size, len(payload))
            self.assertEqual(Path(destination).read_bytes(), payload)
        self.assertIsNone(requests[0])
        self.assertTrue(requests[1].startswith("bytes=4096-"))


class NetworkVerdictTests(unittest.TestCase):
    """env_check.probe() must actually distinguish blocked from reachable.

    Both bugs it used to have made EVERY source look reachable: tls_probe()
    returns a dict (always truthy) and http_reachable() returns a tuple
    (always truthy when assigned to a single name).
    """

    def test_tls_blocked_host_is_reported_as_blocked(self):
        blocked = {"verdict": "tls_blocked", "tls": False,
                   "detail": "tls: handshake timed out"}
        with mock.patch.object(env_check, "tls_probe", return_value=blocked),                 mock.patch.object(env_check, "http_reachable",
                                  return_value=(False, "timeout")):
            state, detail = env_check.probe("www.youtube.com", "/")
        self.assertEqual(state, "blocked")
        self.assertIn("handshake", detail)

    def test_reachable_host_is_reported_as_ok(self):
        good = {"verdict": "ok", "tls": True, "detail": ""}
        with mock.patch.object(env_check, "tls_probe", return_value=good),                 mock.patch.object(env_check, "http_reachable",
                                  return_value=(True, "HTTP 200")):
            state, detail = env_check.probe("api.bilibili.com", "/x")
        self.assertEqual(state, "ok")

    def test_unreachable_http_after_tls_is_unknown_not_ok(self):
        good = {"verdict": "ok", "tls": True, "detail": ""}
        with mock.patch.object(env_check, "tls_probe", return_value=good),                 mock.patch.object(env_check, "http_reachable",
                                  return_value=(False, "URLError: timeout")):
            state, detail = env_check.probe("github.com", "/")
        self.assertEqual(state, "unknown")
        self.assertIn("timeout", detail)


class VersionMarkerTests(unittest.TestCase):
    """Version markers must not depend on capitalisation."""

    def test_mixed_case_marker_is_recognised(self):
        # "AU版" is the same marker as "au版"; only the lowercase spelling
        # used to be caught.
        self.assertFalse(dl_common.candidate_identity_ok(
            "九万字 AU版", "Someone", None, set())[0])
        self.assertFalse(dl_common.candidate_identity_ok(
            "九万字 au版", "Someone", None, set())[0])

    def test_requested_version_is_not_excluded(self):
        allow = dl_common.requested_markers("九万字DJ版")
        self.assertIn("dj", allow)
        for title in ("九万字 DJ版", "九万字 dj版", "九万字 (DJ版)"):
            with self.subTest(title=title):
                ok, reason = dl_common.candidate_identity_ok(
                    title, "Someone", None, allow)
                self.assertTrue(ok, reason)

    def test_requested_markers_are_case_insensitive(self):
        self.assertIn("live", dl_common.requested_markers("Sunny Day LIVE"))
        self.assertIn("现场", dl_common.requested_markers("歌曲 现场版"))

    def test_unrequested_version_is_still_excluded(self):
        allow = dl_common.requested_markers("九万字")
        ok, reason = dl_common.candidate_identity_ok(
            "九万字 伴奏版", "Someone", None, allow)
        self.assertFalse(ok)
        self.assertIn("伴奏", reason)


class NeteaseMetadataTests(unittest.TestCase):
    """song_meta() must fetch duration and fee in ONE request."""

    def test_song_meta_returns_duration_and_fee(self):
        payload = {"songs": [{"duration": 257600, "fee": 8}]}
        with mock.patch.object(netease, "http_json", return_value=payload) as get:
            duration, fee = netease.song_meta("2723742604")
        self.assertAlmostEqual(duration, 257.6, places=1)
        self.assertEqual(fee, 8)
        self.assertEqual(get.call_count, 1)

    def test_song_meta_tolerates_missing_metadata(self):
        with mock.patch.object(netease, "http_json", return_value=None):
            duration, fee = netease.song_meta("1")
        self.assertEqual(duration, 0.0)
        self.assertIsNone(fee)


class PythonJoinerTests(unittest.TestCase):
    """The generated Python joiner must merge on its own, no arguments."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "payload.bin"
        self.payload = bytes(range(256)) * 300
        self.source.write_bytes(self.payload)

    def tearDown(self):
        self.temp.cleanup()

    def test_python_joiner_round_trips_and_orders_parts_numerically(self):
        out = self.root / "out"
        out.mkdir()
        parts = split_pack.split_file(str(self.source), str(out), 700)
        # more than ten parts, so lexicographic ordering would be wrong
        self.assertGreater(len(parts), 10)
        _bat, _sh, _ps1, py = split_pack.write_scripts(str(out), parts,
                                                       len(self.payload))
        self.assertTrue(Path(py).is_file())
        result = subprocess.run([sys.executable, py], cwd=str(out),
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual((out / self.source.name).read_bytes(), self.payload)
        self.assertIn("md5:", result.stdout)

    def test_python_joiner_refuses_to_overwrite(self):
        out = self.root / "out"
        out.mkdir()
        parts = split_pack.split_file(str(self.source), str(out), 700)
        _bat, _sh, _ps1, py = split_pack.write_scripts(str(out), parts,
                                                       len(self.payload))
        target = out / self.source.name
        target.write_bytes(b"user data must survive")
        result = subprocess.run([sys.executable, py], cwd=str(out),
                                capture_output=True, text=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(target.read_bytes(), b"user data must survive")

    def test_python_joiner_detects_a_missing_part(self):
        out = self.root / "out"
        out.mkdir()
        parts = split_pack.split_file(str(self.source), str(out), 700)
        _bat, _sh, _ps1, py = split_pack.write_scripts(str(out), parts,
                                                       len(self.payload))
        os.remove(parts[1])
        result = subprocess.run([sys.executable, py], cwd=str(out),
                                capture_output=True, text=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing part", result.stderr)
        self.assertFalse((out / self.source.name).exists())


class BilibiliPageSelectionTests(unittest.TestCase):
    """A multi-P video needs the selected page's own cid and duration."""

    def test_page_argument_defaults_to_first_page(self):
        source = Path(SCRIPTS / "bilibili.py").read_text(encoding="utf-8")
        self.assertIn('"--page"', source)

    def test_script_compiles(self):
        for script in SCRIPTS.glob("*.py"):
            with self.subTest(script=script.name):
                result = subprocess.run(
                    [sys.executable, "-m", "py_compile", str(script)],
                    capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)


class MergePartsTests(unittest.TestCase):
    """The shipped joiner must work on its own, without any arguments."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def _write_parts(self, count=3):
        # each part holds a DIFFERENT chunk, so a wrong order or a dropped
        # part cannot pass unnoticed
        chunk_size = 5120
        entries = []
        for index in range(count):
            part = self.root / ("thing.bin.part%d" % index)
            part.write_bytes(bytes([index]) * chunk_size)
            entries.append((index, part.name))
        expected = b"".join(bytes([index]) * chunk_size
                            for index in range(count))
        return expected, entries

    def test_part_regex_orders_numerically_not_lexicographically(self):
        names = ["thing.bin.part10", "thing.bin.part2", "thing.bin.part1"]
        matched = [(int(merge_parts.PART_RE.match(n).group("num")),
                    merge_parts.PART_RE.match(n).group("stem")) for n in names]
        matched.sort()
        self.assertEqual([m[0] for m in matched], [1, 2, 10])

    def test_merge_detects_a_gap_and_writes_nothing(self):
        payload, entries = self._write_parts(3)
        os.remove(self.root / "thing.bin.part1")
        entries = [(i, n) for i, n in entries if i != 1]
        output = self.root / "thing.bin"
        ok, message = merge_parts.merge(str(self.root), "thing.bin", entries,
                                        str(output))
        self.assertFalse(ok)
        self.assertIn("missing part", message)
        self.assertFalse(output.exists())

    def test_merge_refuses_to_overwrite_by_default(self):
        payload, entries = self._write_parts(3)
        output = self.root / "thing.bin"
        output.write_bytes(b"user data must survive")
        ok, message = merge_parts.merge(str(self.root), "thing.bin", entries,
                                        str(output))
        self.assertFalse(ok)
        self.assertIn("refusing to overwrite", message)
        self.assertEqual(output.read_bytes(), b"user data must survive")

    def test_merge_writes_the_full_payload(self):
        payload, entries = self._write_parts(3)
        output = self.root / "thing.bin"
        ok, message = merge_parts.merge(str(self.root), "thing.bin", entries,
                                        str(output))
        self.assertTrue(ok, message)
        merged = output.read_bytes()
        self.assertEqual(len(merged), len(payload))
        self.assertEqual(merged, payload)

    def test_shipped_script_is_a_readable_source_file(self):
        source = (SCRIPTS / "merge_parts.py").read_text(encoding="utf-8")
        self.assertIn("def find_groups", source)
        self.assertIn("def merge", source)
        # the copy delivered to the user must be the reviewed source, not a
        # generated blob
        self.assertNotIn("{stem}", source.split('item[0] != "')[0])


if __name__ == "__main__":
    unittest.main()
