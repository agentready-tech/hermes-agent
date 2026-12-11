"""Tests for persistent cli-tools volume initialization, rollback, retention, and 45s budget."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import unittest
from unittest.mock import patch
import zipfile

from deploy.kubernetes import cli_tools_bootstrap as ctb


def make_tar_gz(entries: dict[str, bytes | tuple[str, str]], *, mode: int = 0o755) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in entries.items():
            info = tarfile.TarInfo(name)
            if isinstance(content, tuple) and content[0] == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = content[1]
                tf.addfile(info)
            else:
                raw = content if isinstance(content, bytes) else content.encode("utf-8")
                info.size = len(raw)
                info.mode = mode
                tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (0o100755 << 16)
            zf.writestr(info, data)
    return buf.getvalue()


class CliToolsBootstrapTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "cli-tools"

    def _serve_bytes(self, mapping: dict[str, bytes]):
        calls: list[str] = []

        def download(url, dest_path, *, connect_timeout, deadline):
            calls.append(url)
            if url not in mapping:
                raise ctb.DownloadFailedError(f"404 {url}")
            dest_path.write_bytes(mapping[url])

        return download, calls

    def test_download_cache_hit_and_offline_version_switch(self):
        agy_v1 = make_tar_gz({"antigravity": b"#!/bin/sh\necho agy-v1\n"})
        agy_v2 = make_tar_gz({"antigravity": b"#!/bin/sh\necho agy-v2\n"})
        claude_v1 = b"#!/bin/sh\necho claude-v1\n"
        url_agy_v1 = "https://example.invalid/agy-v1.tar.gz"
        url_agy_v2 = "https://example.invalid/agy-v2.tar.gz"
        url_claude_v1 = "https://example.invalid/claude-v1"
        sha = lambda b: hashlib.sha256(b).hexdigest()

        dl, calls = self._serve_bytes({
            url_agy_v1: agy_v1,
            url_agy_v2: agy_v2,
            url_claude_v1: claude_v1,
        })
        pins_v1 = {
            "agy": {"version": "1.0.0", "url": url_agy_v1, "sha256": sha(agy_v1)},
            "claudeCode": {"version": "2.0.0", "url": url_claude_v1, "sha256": sha(claude_v1)},
        }

        code, status = ctb.bootstrap(self.root, pins_v1, downloader=dl)
        self.assertEqual(code, 0)
        self.assertEqual(status["status"], "ok")
        self.assertEqual(sorted(calls), sorted([url_agy_v1, url_claude_v1]))
        self.assertEqual(
            os.readlink(self.root / "current/agy"),
            f"../versions/agy/1.0.0-{sha(agy_v1)[:12]}",
        )
        self.assertEqual(os.readlink(self.root / "bin/agy"), "../current/agy/agy")
        self.assertEqual(os.readlink(self.root / "bin/claude"), "../current/claudeCode/claude")
        installed = json.loads((self.root / "installed-pins.json").read_text())
        self.assertEqual(installed["agy"]["version"], "1.0.0")
        self.assertEqual(installed["agy"]["archiveSha256"], sha(agy_v1))
        self.assertEqual(len(installed["agy"]["installedContentSha256"]), 64)
        self.assertEqual((self.root / "current/agy/agy").read_bytes(), b"#!/bin/sh\necho agy-v1\n")

        # Repeat with same pins -> strict cache hit, zero downloads.
        calls.clear()
        code, status = ctb.bootstrap(self.root, pins_v1, downloader=dl)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])
        self.assertTrue(status["tools"]["agy"]["cached"])

        # Upgrade agy -> v2 (v1 remains cached as previous version).
        calls.clear()
        pins_v2 = {
            "agy": {"version": "2.0.0", "url": url_agy_v2, "sha256": sha(agy_v2)},
            "claudeCode": pins_v1["claudeCode"],
        }
        code, status = ctb.bootstrap(self.root, pins_v2, downloader=dl)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [url_agy_v2])

        # Switch back to v1 WITHOUT network access (offline switch from versions-index.json).
        def offline_fail(*args, **kwargs):
            raise AssertionError("network must not be called for cached version switch")

        code, status = ctb.bootstrap(self.root, pins_v1, downloader=offline_fail)
        self.assertEqual(code, 0)
        self.assertTrue(status["tools"]["agy"]["cached"])
        installed = json.loads((self.root / "installed-pins.json").read_text())
        self.assertEqual(installed["agy"]["version"], "1.0.0")
        self.assertEqual((self.root / "current/agy/agy").read_bytes(), b"#!/bin/sh\necho agy-v1\n")

    def test_archive_checksum_mismatch_preserves_existing_and_cleans_tmp(self):
        v1 = b"#!/bin/sh\necho v1\n"
        bad_v2 = b"#!/bin/sh\necho tampered\n"
        url1 = "https://example.invalid/claude-1"
        url2 = "https://example.invalid/claude-2"
        sha = lambda b: hashlib.sha256(b).hexdigest()

        dl, _ = self._serve_bytes({url1: v1, url2: bad_v2})
        code, _ = ctb.bootstrap(
            self.root,
            {"claudeCode": {"version": "1.0.0", "url": url1, "sha256": sha(v1)}},
            downloader=dl,
        )
        self.assertEqual(code, 0)

        code, status = ctb.bootstrap(
            self.root,
            {"claudeCode": {"version": "2.0.0", "url": url2, "sha256": "f" * 64}},
            best_effort=True,
            downloader=dl,
        )
        self.assertEqual(code, 0)
        self.assertEqual(status["status"], "degraded")
        self.assertEqual(status["reason"], "checksum_mismatch")
        self.assertEqual(status["tools"]["claudeCode"]["version"], "1.0.0")
        self.assertEqual(list(self.root.glob(".tmp.*")), [])
        self.assertEqual((self.root / "current/claudeCode/claude").read_bytes(), v1)
        installed = json.loads((self.root / "installed-pins.json").read_text())
        self.assertEqual(installed["claudeCode"]["version"], "1.0.0")

    def test_content_tampering_is_detected_and_repaired_on_normal_boot(self):
        blob = make_zip({"claude": b"#!/bin/sh\necho ok\n"})
        url = "https://example.invalid/claude.zip"
        sha = hashlib.sha256(blob).hexdigest()
        dl, calls = self._serve_bytes({url: blob})
        pins = {"claudeCode": {"version": "1.0.0", "url": url, "sha256": sha}}
        ctb.bootstrap(self.root, pins, downloader=dl)
        version_dir = self.root / "versions/claudeCode" / f"1.0.0-{sha[:12]}"
        (version_dir / "claude").write_bytes(b"tampered")

        calls.clear()
        code, status = ctb.bootstrap(self.root, pins, downloader=dl)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [url])
        self.assertEqual((version_dir / "claude").read_bytes(), b"#!/bin/sh\necho ok\n")

    def test_rollback_target_never_hits_network_and_handles_null_baseline(self):
        agy_v1 = make_tar_gz({"agy": b"v1"})
        agy_v2 = make_tar_gz({"agy": b"v2"})
        claude_v2 = b"claude-v2"
        sha = lambda b: hashlib.sha256(b).hexdigest()
        dl, _ = self._serve_bytes({
            "https://example.invalid/agy-1.tgz": agy_v1,
            "https://example.invalid/agy-2.tgz": agy_v2,
            "https://example.invalid/claude-2": claude_v2,
        })
        ctb.bootstrap(
            self.root,
            {"agy": {"version": "1.0.0", "url": "https://example.invalid/agy-1.tgz", "sha256": sha(agy_v1)}},
            downloader=dl,
        )
        baseline_pins = json.loads((self.root / "installed-pins.json").read_text())
        baseline_agy = {
            "version": baseline_pins["agy"]["version"],
            "archiveSha256": baseline_pins["agy"]["archiveSha256"],
            "installedContentSha256": baseline_pins["agy"]["installedContentSha256"],
        }

        # Rollout installs agy v2 and claude v2 (claude baseline was None).
        ctb.bootstrap(
            self.root,
            {
                "agy": {"version": "2.0.0", "url": "https://example.invalid/agy-2.tgz", "sha256": sha(agy_v2)},
                "claudeCode": {"version": "2.0.0", "url": "https://example.invalid/claude-2", "sha256": sha(claude_v2)},
            },
            downloader=dl,
        )

        # Write rollback-target.json and pass desired pins pointing to a v3 URL that MUST NOT be fetched.
        (self.root / "rollback-target.json").write_text(json.dumps({
            "baselineInstalledCliTools": {"agy": baseline_agy, "claudeCode": None},
        }))

        def forbidden_download(*args, **kwargs):
            raise AssertionError("rollback mode must never touch network")

        pins_v3 = {
            "agy": {"version": "3.0.0", "url": "https://example.invalid/v3", "sha256": "a" * 64},
            "claudeCode": {"version": "3.0.0", "url": "https://example.invalid/c3", "sha256": "b" * 64},
        }
        code, status = ctb.bootstrap(self.root, pins_v3, downloader=forbidden_download)
        self.assertEqual(code, 0)
        self.assertTrue(status["rollbackMode"])
        self.assertEqual(status["status"], "ok")
        self.assertEqual((self.root / "current/agy/agy").read_bytes(), b"v1")
        self.assertFalse(os.path.lexists(self.root / "current/claudeCode"))
        self.assertFalse(os.path.lexists(self.root / "bin/claude"))
        installed = json.loads((self.root / "installed-pins.json").read_text())
        self.assertEqual(installed["agy"]["version"], "1.0.0")
        self.assertIsNone(installed["claudeCode"])

    def test_budget_timeout_sets_degraded_null_and_honors_best_effort(self):
        pins = {
            "agy": {"version": "1.0.0", "url": "https://example.invalid/agy", "sha256": "a" * 64},
            "claudeCode": {"version": "1.0.0", "url": "https://example.invalid/claude", "sha256": "b" * 64},
        }
        now = [0.0]

        def slow_clock():
            return now[0]

        def slow_download(url, dest_path, *, connect_timeout, deadline):
            now[0] = 50.0
            raise ctb.InitTimeoutError("exceeded 45s budget")

        code_strict, status = ctb.bootstrap(
            self.root, pins, best_effort=False, budget_sec=45.0, downloader=slow_download, clock=slow_clock
        )
        self.assertEqual(code_strict, 1)
        self.assertEqual(status["status"], "degraded")
        self.assertEqual(status["reason"], "init_timeout")
        self.assertIsNone(status["tools"]["agy"]["version"])
        self.assertIsNone(status["tools"]["claudeCode"]["version"])
        installed = json.loads((self.root / "installed-pins.json").read_text())
        self.assertIsNone(installed["agy"])
        self.assertIsNone(installed["claudeCode"])
        self.assertEqual(list(self.root.glob(".tmp.*")), [])

        now[0] = 0.0
        code_best_effort, status2 = ctb.bootstrap(
            self.root, pins, best_effort=True, budget_sec=45.0, downloader=slow_download, clock=slow_clock
        )
        self.assertEqual(code_best_effort, 0)
        self.assertEqual(status2["status"], "degraded")

    def test_retention_keeps_current_and_one_previous_version(self):
        versions = []
        mapping = {}
        for i in (1, 2, 3):
            data = make_tar_gz({"claude": f"v{i}".encode()})
            url = f"https://example.invalid/c{i}.tgz"
            mapping[url] = data
            versions.append({"version": f"{i}.0.0", "url": url, "sha256": hashlib.sha256(data).hexdigest()})

        dl, _ = self._serve_bytes(mapping)
        for v in versions:
            code, _ = ctb.bootstrap(self.root, {"claudeCode": v}, downloader=dl)
            self.assertEqual(code, 0)

        kept = sorted(p.name for p in (self.root / "versions/claudeCode").iterdir())
        self.assertEqual(len(kept), 2)
        self.assertTrue(any(name.startswith("2.0.0-") for name in kept))
        self.assertTrue(any(name.startswith("3.0.0-") for name in kept))
        index = json.loads((self.root / "metadata/versions-index.json").read_text())
        self.assertEqual(sorted(index["tools"]["claudeCode"].keys()), kept)
        # Ensure metadata files live strictly outside versions/.
        self.assertFalse(any(p.name.endswith(".json") for p in (self.root / "versions/claudeCode").rglob("*.json")))

    def test_rejects_path_traversal_and_escaping_symlink_in_archive(self):
        evil_tar = make_tar_gz({"../escape": b"bad"})
        url_evil = "https://example.invalid/evil.tgz"
        dl, _ = self._serve_bytes({url_evil: evil_tar})
        code, status = ctb.bootstrap(
            self.root,
            {"claudeCode": {"version": "1.0.0", "url": url_evil, "sha256": hashlib.sha256(evil_tar).hexdigest()}},
            best_effort=False,
            downloader=dl,
        )
        self.assertEqual(code, 1)
        self.assertEqual(status["status"], "degraded")
        self.assertEqual(status["reason"], "download_failed")

        sym_tar = make_tar_gz({"link": ("symlink", "/etc/passwd"), "claude": b"ok"})
        url_sym = "https://example.invalid/sym.tgz"
        dl2, _ = self._serve_bytes({url_sym: sym_tar})
        code, status = ctb.bootstrap(
            self.root,
            {"claudeCode": {"version": "1.0.0", "url": url_sym, "sha256": hashlib.sha256(sym_tar).hexdigest()}},
            best_effort=False,
            downloader=dl2,
        )
        self.assertEqual(code, 1)
        self.assertEqual(status["reason"], "download_failed")

    def test_lock_timeout_sets_degraded_init_timeout(self):
        pins = {"claudeCode": {"version": "1.0.0", "url": "https://example.invalid/c", "sha256": "a" * 64}}
        with patch.object(ctb, "acquire_install_lock", side_effect=ctb.InitTimeoutError("lock busy")):
            code, status = ctb.bootstrap(self.root, pins, best_effort=True)
        self.assertEqual(code, 0)
        self.assertEqual(status["status"], "degraded")
        self.assertEqual(status["reason"], "init_timeout")
        saved = json.loads((self.root / "status.json").read_text())
        self.assertEqual(saved["reason"], "init_timeout")


if __name__ == "__main__":
    unittest.main()
