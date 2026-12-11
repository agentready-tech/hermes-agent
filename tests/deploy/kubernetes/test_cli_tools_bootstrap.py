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

    def test_budget_timeout_aborts_real_slow_http_body_and_mid_unpack_before_activation(self):
        import http.server
        import threading
        import time

        tar_bytes = make_tar_gz({"agy": b"v1", "claude": b"v1"})
        sha = hashlib.sha256(tar_bytes).hexdigest()

        class SlowTrickleHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "1600")
                self.end_headers()
                for _ in range(100):
                    try:
                        self.wfile.write(b"0123456789abcdef")
                        self.wfile.flush()
                    except OSError:
                        break
                    time.sleep(0.025)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowTrickleHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        pins = {
            "agy": {"version": "1.0.0", "url": f"http://127.0.0.1:{port}/agy.tgz", "sha256": sha},
            "claudeCode": {"version": "1.0.0", "url": f"http://127.0.0.1:{port}/claude.tgz", "sha256": "b" * 64},
        }
        started = time.monotonic()
        code_strict, status = ctb.bootstrap(self.root, pins, best_effort=False, budget_sec=0.35)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.85)
        self.assertEqual(code_strict, 1)
        self.assertEqual(status["status"], "degraded")
        self.assertEqual(status["reason"], "init_timeout")
        self.assertIsNone(status["tools"]["agy"]["version"])
        self.assertIsNone(status["tools"]["claudeCode"]["version"])
        installed = json.loads((self.root / "installed-pins.json").read_text())
        self.assertIsNone(installed["agy"])
        self.assertIsNone(installed["claudeCode"])
        self.assertEqual(list(self.root.glob(".tmp.*")), [])

        # Best-effort mode returns 0 on timeout.
        code_best_effort, status2 = ctb.bootstrap(self.root, pins, best_effort=True, budget_sec=0.25)
        self.assertEqual(code_best_effort, 0)
        self.assertEqual(status2["status"], "degraded")
        self.assertEqual(status2["reason"], "init_timeout")

        # Real deadline exhaustion MID-UNPACK during streaming tar.next().
        multi_files = {"agy": b"v2", **{f"lib/mod_{i}.txt": f"payload-{i}".encode() for i in range(9)}}
        multi_tar = make_tar_gz(multi_files)
        multi_sha = hashlib.sha256(multi_tar).hexdigest()
        dl, _ = self._serve_bytes({"https://example.invalid/agy-multi.tgz": multi_tar})
        state = {"now": 0.0, "members_seen": 0}
        real_next = tarfile.TarFile.next

        def timed_next(tf_self):
            member = real_next(tf_self)
            if member is not None:
                state["members_seen"] += 1
                if state["members_seen"] >= 3:
                    state["now"] = 100.0
            return member

        with patch.object(tarfile.TarFile, "next", autospec=True, side_effect=timed_next):
            code_unpack, status_unpack = ctb.bootstrap(
                self.root,
                {"agy": {"version": "2.0.0", "url": "https://example.invalid/agy-multi.tgz", "sha256": multi_sha}},
                best_effort=False,
                budget_sec=45.0,
                downloader=dl,
                clock=lambda: state["now"],
            )
        self.assertEqual(code_unpack, 1)
        self.assertEqual(status_unpack["reason"], "init_timeout")
        self.assertEqual(state["members_seen"], 3)
        self.assertFalse(os.path.lexists(self.root / "current/agy"))
        self.assertEqual(list(self.root.glob(".tmp.*")), [])

    def test_crash_between_symlink_flip_and_receipt_write_reconciles_for_bootstrap_and_reader(self):
        agy_v1 = make_tar_gz({"agy": b"v1"})
        agy_v2 = make_tar_gz({"agy": b"v2"})
        sha = lambda b: hashlib.sha256(b).hexdigest()
        dl, calls = self._serve_bytes({
            "https://example.invalid/agy-1.tgz": agy_v1,
            "https://example.invalid/agy-2.tgz": agy_v2,
        })
        pin_v1 = {"version": "1.0.0", "url": "https://example.invalid/agy-1.tgz", "sha256": sha(agy_v1)}
        pin_v2 = {"version": "2.0.0", "url": "https://example.invalid/agy-2.tgz", "sha256": sha(agy_v2)}
        self.assertEqual(ctb.bootstrap(self.root, {"agy": pin_v1}, downloader=dl)[0], 0)
        self.assertEqual(ctb.bootstrap(self.root, {"agy": pin_v2}, downloader=dl)[0], 0)
        pins_after_v2 = json.loads((self.root / "installed-pins.json").read_text())

        # Simulate a crash right after writing pending-activation.json -> v2 and flipping current/agy,
        # while installed-pins.json and bin/agy still point to v1.
        v1_key = f"1.0.0-{sha(agy_v1)[:12]}"
        v2_key = f"2.0.0-{sha(agy_v2)[:12]}"
        (self.root / "installed-pins.json").write_text(json.dumps({
            "agy": {
                "version": "1.0.0",
                "archiveSha256": sha(agy_v1),
                "installedContentSha256": ctb.compute_installed_content_sha256(self.root / "versions/agy" / v1_key),
                "activePath": str(self.root / "versions/agy" / v1_key),
            }
        }))
        os.unlink(self.root / "current/agy")
        os.symlink(f"../versions/agy/{v2_key}", self.root / "current/agy")
        ctb._atomic_write_json(
            self.root / ctb.PENDING_ACTIVATION_REL,
            {
                "schemaVersion": 1,
                "transitions": [{
                    "tool": "agy",
                    "binName": "agy",
                    "targetKey": v2_key,
                    "pin": pins_after_v2["agy"],
                }],
            },
        )
        # External baseline reader under .install.lock MUST finish pending switch and never see v1/v2 drift.
        consistent_pins = ctb.reconcile_and_read_pins(self.root)
        self.assertEqual(consistent_pins["agy"]["version"], "2.0.0")
        self.assertEqual((self.root / "bin/agy").read_bytes(), b"v2")
        self.assertFalse((self.root / ctb.PENDING_ACTIVATION_REL).exists())

        # Manual symlink flip back to v1 without journal also reconciles cleanly on next bootstrap without network.
        os.unlink(self.root / "current/agy")
        os.symlink(f"../versions/agy/{v1_key}", self.root / "current/agy")
        calls.clear()
        code, _ = ctb.bootstrap(self.root, {"agy": pin_v1}, downloader=dl)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])
        installed = json.loads((self.root / "installed-pins.json").read_text())
        self.assertEqual(installed["agy"]["version"], "1.0.0")
        self.assertEqual((self.root / "bin/agy").read_bytes(), b"v1")

    def test_corrupted_active_cache_and_failed_redownload_deactivates_corrupted_tool_even_in_best_effort(self):
        agy_v1 = make_tar_gz({"agy": b"v1-good"})
        sha = hashlib.sha256(agy_v1).hexdigest()
        dl, _ = self._serve_bytes({"https://example.invalid/agy-1.tgz": agy_v1})
        pin_v1 = {"version": "1.0.0", "url": "https://example.invalid/agy-1.tgz", "sha256": sha}
        self.assertEqual(ctb.bootstrap(self.root, {"agy": pin_v1}, downloader=dl)[0], 0)

        # Tamper with active binary on disk; re-download fails -> MUST deactivate symlinks and set null.
        (self.root / "current/agy/agy").write_bytes(b"TAMPERED-BINARY")
        failing_dl, _ = self._serve_bytes({})
        code, status = ctb.bootstrap(self.root, {"agy": pin_v1}, best_effort=True, downloader=failing_dl)
        self.assertEqual(code, 0)
        self.assertEqual(status["status"], "degraded")
        self.assertEqual(status["reason"], "checksum_mismatch")
        self.assertIsNone(status["tools"]["agy"]["version"])
        self.assertTrue(status["tools"]["agy"]["deactivatedCorruptedActive"])
        self.assertFalse(os.path.lexists(self.root / "current/agy"))
        self.assertFalse(os.path.lexists(self.root / "bin/agy"))
        installed = json.loads((self.root / "installed-pins.json").read_text())
        self.assertIsNone(installed["agy"])

        # By contrast, intact active v1 + failed upgrade to v2 STILL retains intact v1.
        self.assertEqual(ctb.bootstrap(self.root, {"agy": pin_v1}, downloader=dl)[0], 0)
        pin_v2 = {"version": "2.0.0", "url": "https://example.invalid/agy-2-missing.tgz", "sha256": "b" * 64}
        code2, status2 = ctb.bootstrap(self.root, {"agy": pin_v2}, best_effort=True, downloader=failing_dl)
        self.assertEqual(code2, 0)
        self.assertEqual(status2["status"], "degraded")
        self.assertEqual(status2["tools"]["agy"]["version"], "1.0.0")
        self.assertEqual((self.root / "bin/agy").read_bytes(), b"v1-good")

    def test_rollback_target_rejects_empty_incomplete_or_partially_corrupt_snapshot_without_partial_flip(self):
        agy_v1 = make_tar_gz({"agy": b"v1"})
        agy_v2 = make_tar_gz({"agy": b"v2"})
        claude_v1 = b"c1"
        claude_v2 = b"c2"
        sha = lambda b: hashlib.sha256(b).hexdigest()
        dl, _ = self._serve_bytes({
            "https://example.invalid/agy-1.tgz": agy_v1,
            "https://example.invalid/agy-2.tgz": agy_v2,
            "https://example.invalid/claude-1": claude_v1,
            "https://example.invalid/claude-2": claude_v2,
        })
        ctb.bootstrap(
            self.root,
            {
                "agy": {"version": "1.0.0", "url": "https://example.invalid/agy-1.tgz", "sha256": sha(agy_v1)},
                "claudeCode": {"version": "1.0.0", "url": "https://example.invalid/claude-1", "sha256": sha(claude_v1)},
            },
            downloader=dl,
        )
        baseline = json.loads((self.root / "installed-pins.json").read_text())
        ctb.bootstrap(
            self.root,
            {
                "agy": {"version": "2.0.0", "url": "https://example.invalid/agy-2.tgz", "sha256": sha(agy_v2)},
                "claudeCode": {"version": "2.0.0", "url": "https://example.invalid/claude-2", "sha256": sha(claude_v2)},
            },
            downloader=dl,
        )

        # Empty object {} and empty baselineInstalledCliTools MUST fail closed.
        for bad_rollback in ({}, {"baselineInstalledCliTools": {}}, {"baselineInstalledCliTools": {"agy": baseline["agy"]}}):
            (self.root / "rollback-target.json").write_text(json.dumps(bad_rollback))
            code, status = ctb.bootstrap(self.root, {"agy": None, "claudeCode": None}, best_effort=False)
            self.assertEqual(code, 1)
            self.assertEqual(status["reason"], "checksum_mismatch")
            self.assertEqual((self.root / "current/agy/agy").read_bytes(), b"v2")
            self.assertEqual((self.root / "current/claudeCode/claude").read_bytes(), b"c2")

        # Partial corruption (valid agy baseline + tampered claudeCode sha) MUST NOT flip agy alone!
        (self.root / "rollback-target.json").write_text(json.dumps({
            "baselineInstalledCliTools": {
                "agy": {k: baseline["agy"][k] for k in ("version", "archiveSha256", "installedContentSha256")},
                "claudeCode": {
                    "version": "1.0.0",
                    "archiveSha256": baseline["claudeCode"]["archiveSha256"],
                    "installedContentSha256": "0" * 64,
                },
            }
        }))
        code, status = ctb.bootstrap(self.root, {}, best_effort=False)
        self.assertEqual(code, 1)
        self.assertEqual(status["reason"], "checksum_mismatch")
        self.assertEqual((self.root / "current/agy/agy").read_bytes(), b"v2")
        self.assertEqual((self.root / "current/claudeCode/claude").read_bytes(), b"c2")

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
