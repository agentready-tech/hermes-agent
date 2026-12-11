"""Public publication authority, clean image guardrails, and immutable Hermes source identity."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from deploy.kubernetes import publish_release as publish


def _write_oci_layout(layout: Path, layers_spec: list[list[tuple[str, bytes, str | None]]], ref_name: str | None = None) -> str:
    """Create a valid multi-layer OCI layout on disk; entries are (path, content_bytes, symlink_target_or_none)."""
    blobs = layout / "blobs/sha256"
    blobs.mkdir(parents=True, exist_ok=True)
    layer_descriptors = []
    for entries in layers_spec:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for member_path, payload, symlink_target in entries:
                info = tarfile.TarInfo(name=member_path)
                if symlink_target is not None:
                    info.type = tarfile.SYMTYPE
                    info.linkname = symlink_target
                    tf.addfile(info)
                else:
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))
        raw_tar = buf.getvalue()
        sha = hashlib.sha256(raw_tar).hexdigest()
        (blobs / sha).write_bytes(raw_tar)
        layer_descriptors.append({"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": f"sha256:{sha}", "size": len(raw_tar)})
    cfg = json.dumps({"architecture": "amd64", "os": "linux"}).encode()
    cfg_sha = hashlib.sha256(cfg).hexdigest()
    (blobs / cfg_sha).write_bytes(cfg)
    manifest = json.dumps({
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": f"sha256:{cfg_sha}", "size": len(cfg)},
        "layers": layer_descriptors,
    }).encode()
    man_sha = hashlib.sha256(manifest).hexdigest()
    (blobs / man_sha).write_bytes(manifest)
    digest = f"sha256:{man_sha}"
    entry = {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": digest, "size": len(manifest)}
    if ref_name is not None:
        entry["annotations"] = {"org.opencontainers.image.ref.name": ref_name}
    (layout / "oci-layout").write_text(json.dumps({"imageLayoutVersion": "1.0.0"}))
    (layout / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": [entry]}))
    return digest


class PublicationTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {'GITHUB_REPOSITORY': publish.PUBLISHER_REPOSITORY})
        environment.start()
        self.addCleanup(environment.stop)

    def test_visibility_must_be_public_and_repository_ownership_is_enforced(self):
        for visibility in ("public", "private", "internal"):
            value = {"id": 16663531, "name": "agentsee-worker-hermes", "owner": {"login": "agentready-tech"},
                "visibility": visibility, "repository": {"full_name": publish.PUBLISHER_REPOSITORY}}
            if visibility == "public":
                self.assertEqual(publish.registration(value)["packageVisibility"], visibility)
            else:
                with self.assertRaises(ValueError):
                    publish.registration(value)
            for repository in ({"full_name": publish.SOURCE_REPOSITORY}, {"full_name": "another/hermes-agent"}):
                with self.assertRaises(ValueError):
                    publish.registration({**value, "repository": repository})
        with self.assertRaises(ValueError):
            publish.registration({"repository": {"full_name": "agentready-tech/hermes-agent"}})
        observed = {"id": 16663531, "name": "agentsee-worker-hermes", "owner": {"login": "agentready-tech"},
                    "visibility": "public", "repository": None}
        self.assertFalse(publish.registration(observed)['packageRepositoryAssociationAvailable'])

    def test_published_manifest_uses_the_same_package_before_and_after_push(self):
        package = {"id": 16663531, "name": "agentsee-worker-hermes", "owner": {"login": "agentready-tech"},
            "visibility": "public", "repository": {"full_name": publish.PUBLISHER_REPOSITORY}}
        path = "orgs/agentready-tech/packages/container/agentsee-worker-hermes"
        digest = "sha256:" + "a" * 64
        calls = []

        def command(args, **kwargs):
            calls.append(args)
            if args[:2] == ["gh", "api"]:
                if args[2] == "repos/" + publish.PUBLISHER_REPOSITORY:
                    return json.dumps({"private": True}).encode()
                self.assertEqual(args[2], path)
                return json.dumps(package).encode()
            if args[:2] == ["skopeo", "inspect"]:
                return digest.encode()
            return b""

        def lookup(args, **kwargs):
            if args[0] == "gh":
                self.assertEqual(args, ["gh", "api", path])
                return subprocess.CompletedProcess(args, 0, json.dumps(package).encode(), b"")
            return subprocess.CompletedProcess(args, 1, b"", b"manifest unknown")

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "GH_TOKEN": "fixture-token", "GITHUB_ACTOR": "fixture"}), \
                patch.object(publish, "output_root", return_value=Path(directory)), \
                patch.object(publish, "phase"), patch.object(publish, "run", side_effect=command), \
                patch.object(publish.subprocess, "run", side_effect=lookup):
            image, facts = publish.publish(publish.IMAGE + ":2026.11.7.1")
        self.assertEqual(image, publish.IMAGE + "@" + digest)
        self.assertEqual(facts["packageVisibility"], "public")
        self.assertEqual(facts["sourceRepository"], publish.SOURCE_REPOSITORY)
        self.assertEqual(facts["packagePublisherRepository"], publish.PUBLISHER_REPOSITORY)
        self.assertIn(["gh", "api", path], calls)

    def test_clean_image_probe_rejects_bundled_claude_regular_agy_or_registry_images(self):
        clean_layer = [
            ("opt/hermes/inert/antigravity/settings.json", b"{}", None),
            ("opt/hermes/inert/antigravity/agy", b"", publish.AGY_SYMLINK_TARGET),
            ("opt/hermes/tools/environments/kubernetes_lifecycle.py", b"# clean runtime code\n", None),
        ]
        with tempfile.TemporaryDirectory() as directory:
            layout = Path(directory) / "clean-oci"
            _write_oci_layout(layout, [clean_layer])
            result = publish.verify_oci_layout_layers(layout, require_agy_symlink=True)
        self.assertTrue(result["cleanPublicImageVerified"])
        self.assertEqual(result["layersScanned"], 1)
        self.assertEqual(result["agySymlinkTarget"], publish.AGY_SYMLINK_TARGET)

        # Even if a later layer whiteouts/deletes an artifact from layer 0, layer 0 MUST still reject it.
        bad_layer0_cases = [
            ("registry-images.json", ("opt/hermes/deploy/kubernetes/registry-images.json", b"{}", None)),
            ("claude-bin", ("usr/local/bin/claude", b"#!/bin/sh\n", None)),
            ("claude-pkg", ("usr/local/lib/node_modules/@anthropic-ai/claude-code/package.json", b"{}", None)),
            ("inert-agy", ("opt/hermes/inert-agy/agy", b"binary", None)),
            ("regular-agy", ("opt/hermes/inert/antigravity/agy", b"binary", None)),
            ("wrong-agy-symlink", ("opt/hermes/inert/antigravity/agy", b"", "/tmp/wrong-agy")),
            ("agentsee-mike-code", ("opt/hermes/tools/foo.py", b"NS = 'agentsee-mike'\n", None)),
        ]
        for label, bad_entry in bad_layer0_cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                layout = Path(directory) / "bad-oci"
                layer0 = [bad_entry]
                # Layer 1 "deletes" / replaces bad_entry cleanly (whiteout + valid symlink).
                layer1 = [
                    ("opt/hermes/.wh..wh..opq", b"", None),
                    ("opt/hermes/inert/antigravity/agy", b"", publish.AGY_SYMLINK_TARGET),
                ]
                _write_oci_layout(layout, [layer0, layer1])
                with self.assertRaises(ValueError):
                    publish.verify_oci_layout_layers(layout, require_agy_symlink=True)

        with patch.object(publish, "run") as runner, patch.object(publish, "verify_oci_layout_layers", return_value={"cleanPublicImageVerified": True, "layersScanned": 2}):
            proof = publish.verify_clean_image_layers("fixture/image:1")
        self.assertTrue(proof["cleanPublicImageVerified"])
        self.assertEqual(runner.call_args.args[0][:3], ["skopeo", "copy", "--dest-oci-accept-uncompressed-layers"])
        self.assertEqual(runner.call_args.args[0][3], "docker-daemon:fixture/image:1")

    def test_registry_failure_is_checked_before_source_export_and_build(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(publish, 'output_root', return_value=Path(directory) / 'release'), \
                patch.object(publish, 'phase'), patch.object(publish, 'release_request', return_value=('a' * 40, '2026.11.7.6')), \
                patch.object(publish, 'registry_preflight', side_effect=ValueError('PACKAGE_ACCESS_REQUIRED')), \
                patch.object(publish, 'prepare') as prepare, patch.object(publish, 'build') as build:
            with self.assertRaisesRegex(ValueError, 'PACKAGE_ACCESS_REQUIRED'):
                publish.main()
            prepare.assert_not_called()
            build.assert_not_called()

    def test_missing_package_cannot_be_created_implicitly(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            'GH_TOKEN': 'fixture-token', 'GITHUB_ACTOR': 'fixture'}), \
                patch.object(publish, 'output_root', return_value=Path(directory)), \
                patch.object(publish, 'run', return_value=b'{"private":true}') as command, \
                patch.object(publish.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, b'', b'HTTP 404')):
            with self.assertRaisesRegex(ValueError, 'must already exist'):
                publish.registry_preflight(publish.IMAGE + ':2026.11.7.6')
            self.assertFalse(any(call.args[0][:2] == ['docker', 'push'] for call in command.call_args_list))

    def test_failed_build_keeps_only_a_bounded_redacted_private_diagnostic(self):
        def fail(args, **options):
            options['stdout'].write(b'x' * 23000 + b' fixture-workflow-token failed download')
            options['stdout'].flush()
            raise subprocess.CalledProcessError(1, args)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(publish, 'output_root', return_value=Path(directory)), \
                patch.dict(os.environ, {'GH_TOKEN': 'fixture-workflow-token'}), \
                patch.object(publish.subprocess, 'run', side_effect=fail):
            with self.assertRaises(subprocess.CalledProcessError):
                publish.run(['docker', 'build', '.'], log='native-build.log')
            failure = Path(directory) / 'failure.private.log'
            self.assertLessEqual(len(failure.read_bytes()), 20000)
            self.assertNotIn(b'fixture-workflow-token', failure.read_bytes())
            self.assertIn(b'[REDACTED] failed download', failure.read_bytes())
            self.assertEqual(failure.stat().st_mode & 0o777, 0o600)


class RegistryPullTests(unittest.TestCase):
    def test_registry_roundtrip_verifies_all_blobs_and_anonymous_pull(self):
        candidate = publish.IMAGE + ':2026.11.7.3'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            observed = {}
            clean_layer = [
                ("opt/hermes/inert/antigravity/settings.json", b"{}", None),
                ("opt/hermes/inert/antigravity/agy", b"", publish.AGY_SYMLINK_TARGET),
            ]
            staged = root / 'staged-oci'
            digest = _write_oci_layout(staged, [clean_layer], ref_name=candidate)
            image = publish.IMAGE + '@' + digest

            def pull(args, **kwargs):
                observed["args"] = args
                observed["env"] = kwargs.get("env") or {}
                observed["auth_dir_files"] = list(Path(observed["env"]["DOCKER_CONFIG"]).iterdir())
                destination = args[-1]
                self.assertEqual(destination, 'oci:' + str(root / 'oci') + ':' + candidate)
                import shutil
                shutil.copytree(staged, root / 'oci')

            with patch.object(publish, 'output_root', return_value=root), patch.object(publish, 'phase'), \
                    patch.object(publish, 'run', side_effect=pull):
                proof = publish.verify_registry_pull(image, candidate)
            self.assertIn('--src-no-creds', observed["args"])
            self.assertEqual(observed["auth_dir_files"], [])
            self.assertNotEqual(observed["env"].get("DOCKER_CONFIG"), os.environ.get("DOCKER_CONFIG", ""))
            self.assertTrue(proof['registryFullPullVerified'])
            self.assertTrue(proof['anonymousPullVerified'])
            self.assertEqual(proof['layersScanned'], 1)
            self.assertFalse(proof['imageArchivePublished'])
            self.assertFalse(list(root.glob('*.tar')))
        with self.assertRaises(ValueError):
            publish.verify_registry_pull(image, 'release')
