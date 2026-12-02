"""Offline canary guards and transport/credential failure contracts."""

import base64
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
SPEC = importlib.util.spec_from_file_location("ci_registry_canary", ROOT / ".github/scripts/ci_registry_canary.py")
CANARY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CANARY)
TOKEN = "synthetic-job-token:/+$42"
COMMIT = "a" * 40
IDENTITY = "sha256:" + "b" * 64
DIGEST = "sha256:" + "c" * 64


class CanaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.event = self.work / "event.json"
        self.event.write_text(json.dumps({"inputs": {"registry_canary": "true", "image_name": CANARY.PROJECT}}))
        self.environment = dict(RUNNER_TEMP=str(self.work), GITHUB_EVENT_PATH=str(self.event),
                                GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REPOSITORY=CANARY.REPOSITORY,
                                GITHUB_SHA=COMMIT, GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1",
                                CI_SECRET_GITHUB_TOKEN=TOKEN, REGISTRY_PASSWORD=TOKEN, REGISTRY_USERNAME="robot",
                                PATH="/usr/bin:/bin")
        patch.dict(os.environ, self.environment, clear=True).start()
        self.addCleanup(patch.stopall)
        self.calls = []
        self.output = self.work / "result"
        self.record = dict(image_id=IDENTITY, image_layers=2)

    def destination(self):
        return "ghcr.io/heatmiser/codex-ai-helpers:manual-123-1-" + COMMIT[:7]

    def fake_build(self, project, channel, output):
        self.assertEqual((project, channel), (CANARY.PROJECT, "devel"))
        private = CANARY.ci.new_private(output)
        (private / "publication").mkdir()
        self.assertEqual(os.environ["CI_SECRET_GITHUB_TOKEN"], TOKEN)
        self.assertTrue(os.environ["CI_SECRET_AH_TOKEN"].startswith("synthetic-ghcr-"))
        return self.record

    def fake_publish(self, project, channel, output):
        self.calls.append(("publish", [], {}))
        return dict(tags=[self.destination()], digest=DIGEST)

    def captured(self, stage, argv, private, **kwargs):
        self.calls.append((stage, argv, kwargs))
        value = ""
        if stage == "image-id":
            value = IDENTITY
        if stage.startswith("store-"):
            value = str(private / ("graph" if stage.endswith("graphroot") else "run"))
        if stage == "rootless":
            value = "true"
        path = private / (stage + ".stdout")
        path.write_text(value)
        (private / (stage + ".stderr")).write_text("")
        if stage == "login":
            Path(argv[argv.index("--authfile") + 1]).write_text(TOKEN)
        return path

    def execute(self, **extra):
        with patch.object(CANARY.shutil, "which", return_value="/usr/bin/podman"), \
                patch.object(CANARY.ci, "captured", side_effect=self.captured), \
                patch.object(CANARY.ci, "build", side_effect=self.fake_build), \
                patch.object(CANARY.ci, "publish", side_effect=self.fake_publish), \
                patch.object(CANARY.ci, "inspect_oci", return_value=extra.get("layers", 2)):
            CANARY.run(self.output)

    def test_roundtrip_pulls_digest_and_runs_by_image_id_in_separate_store(self):
        self.execute()
        pull = next(argv for stage, argv, _ in self.calls if stage == "pull")
        self.assertEqual(pull[-1], "ghcr.io/heatmiser/codex-ai-helpers@" + DIGEST)
        checks = [argv for stage, argv, _ in self.calls if stage.startswith("runtime-")]
        self.assertEqual(len(checks), 8)
        self.assertTrue(all(IDENTITY in argv and "--pull=never" in argv and "--network=none" in argv for argv in checks))
        for name in ("build-store", "pull-store"):
            wrapper = (self.output / "private" / name / "bin/podman").read_text()
            self.assertIn(str(self.output / "private" / name / "graph"), wrapper)
            self.assertIn("--root", wrapper)
            self.assertIn("--runroot", wrapper)
        public = self.output / "public"
        self.assertEqual({p.name for p in public.iterdir()}, {"SUMMARY.json", "SHA256SUMS"})
        summary = json.loads((public / "SUMMARY.json").read_text())
        self.assertEqual(summary["registry_digest"], DIGEST)
        self.assertEqual(summary["status"], "PASS")
        self.assertEqual((public / "SHA256SUMS").read_text(), CANARY.ci.digest(public / "SUMMARY.json") + "  SUMMARY.json\n")
        self.assertFalse(list((self.output / "private").glob("**/auth.json")))
        self.assertNotIn(TOKEN, (public / "SUMMARY.json").read_text())

    def test_rejects_nonmanual_wrong_repository_selection_or_missing_opt_in_before_build(self):
        for key, value in (("GITHUB_EVENT_NAME", "push"), ("GITHUB_REPOSITORY", "fork/ee-builds"),
                           ("REGISTRY_PASSWORD", "different"), ("GITHUB_RUN_ATTEMPT", "0")):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), \
                    patch.object(CANARY.ci, "build") as build, self.assertRaises(Exception):
                CANARY.run(self.output)
            build.assert_not_called()
            self.assertFalse(self.output.exists())
        for inputs in ({}, {"registry_canary": "false", "image_name": CANARY.PROJECT},
                       {"registry_canary": "true", "image_name": "all"}):
            self.event.write_text(json.dumps({"inputs": inputs}))
            with self.subTest(inputs=inputs), self.assertRaises(Exception):
                CANARY.run(self.output)
            self.assertFalse(self.output.exists())

    def test_image_mismatch_prevents_pulled_runtime_and_public_summary(self):
        original = self.captured
        def mismatch(stage, argv, private, **kwargs):
            path = original(stage, argv, private, **kwargs)
            if stage == "image-id":
                path.write_text("sha256:" + "d" * 64)
            return path
        self.captured = mismatch
        with self.assertRaisesRegex(CANARY.ci.PublicError, "Pulled image differs"):
            self.execute()
        self.assertEqual(len([s for s, _, _ in self.calls if s.startswith("runtime-")]), 4)
        self.assertFalse((self.output / "public").exists())
        self.assertFalse((self.output / "private/roundtrip/auth.json").exists())

    def test_pull_failure_cleans_auth_and_restores_environment(self):
        original = self.captured
        def failed(stage, argv, private, **kwargs):
            if stage == "pull":
                raise RuntimeError(TOKEN)
            return original(stage, argv, private, **kwargs)
        self.captured = failed
        with self.assertRaises(RuntimeError):
            self.execute()
        self.assertEqual(os.environ["PATH"], self.environment["PATH"])
        self.assertNotIn("CI_SECRET_AH_TOKEN", os.environ)
        self.assertFalse(list((self.output / "private").glob("**/auth.json")))
        self.assertFalse((self.output / "public").exists())

    def test_wrong_published_destination_prevents_registry_pull(self):
        self.fake_publish = lambda *args: dict(tags=["ghcr.io/heatmiser/codex-ai-helpers:latest"], digest=DIGEST)
        with self.assertRaisesRegex(CANARY.ci.PublicError, "Unexpected canary publication"):
            self.execute()
        self.assertFalse(any(stage == "pull" for stage, _, _ in self.calls))
        self.assertFalse((self.output / "public").exists())

    def test_publication_failure_never_attempts_pull_or_summary(self):
        def failed(*args):
            raise CANARY.ci.PublicError("Publication failed")
        self.fake_publish = failed
        with self.assertRaisesRegex(CANARY.ci.PublicError, "Publication failed"):
            self.execute()
        self.assertFalse(any(stage == "pull" for stage, _, _ in self.calls))
        self.assertFalse((self.output / "public").exists())

    def test_incorrect_engine_store_blocks_build(self):
        original = self.captured
        def wrong_store(stage, argv, private, **kwargs):
            path = original(stage, argv, private, **kwargs)
            if stage == "store-graphroot":
                path.write_text("/unexpected/shared/store")
            return path
        self.captured = wrong_store
        with self.assertRaisesRegex(CANARY.ci.PublicError, "Unexpected Podman store"):
            self.execute()
        self.assertFalse(any(stage == "publish" for stage, _, _ in self.calls))
        self.assertEqual(os.environ["PATH"], self.environment["PATH"])

    def test_layer_mismatch_blocks_summary(self):
        with self.assertRaisesRegex(CANARY.ci.PublicError, "layer count"):
            self.execute(layers=3)
        self.assertFalse((self.output / "public").exists())

    def test_encoded_token_in_publication_diagnostics_blocks_summary(self):
        original = self.fake_publish
        def contaminated(*args):
            result = original(*args)
            (self.output / "private/build/private/publication/push-0.stderr").write_bytes(
                base64.b64encode(TOKEN.encode()))
            return result
        self.fake_publish = contaminated
        with self.assertRaisesRegex(CANARY.ci.PublicError, "Known credential"):
            self.execute()
        self.assertFalse((self.output / "public").exists())

    def test_scan_failure_in_pulled_oci_never_emits_summary(self):
        with patch.object(CANARY.shutil, "which", return_value="/usr/bin/podman"), \
                patch.object(CANARY.ci, "captured", side_effect=self.captured), \
                patch.object(CANARY.ci, "build", side_effect=self.fake_build), \
                patch.object(CANARY.ci, "publish", side_effect=self.fake_publish), \
                patch.object(CANARY.ci, "inspect_oci", side_effect=CANARY.ci.PublicError("Known credential")), \
                self.assertRaises(CANARY.ci.PublicError):
            CANARY.run(self.output)
        self.assertFalse((self.output / "public").exists())
        self.assertFalse((self.output / "private/roundtrip/auth.json").exists())

    def test_runtime_children_strip_credentials(self):
        private = self.work / "private"
        private.mkdir()
        environment = CANARY.ci.child_env(private)
        for name in ("REGISTRY_PASSWORD", "REGISTRY_USERNAME", "CI_SECRET_GITHUB_TOKEN"):
            self.assertNotIn(name, environment)

    def test_cli_failure_hides_arbitrary_exception_and_warns_about_partial_publication(self):
        stderr = io.StringIO()
        with patch.object(sys, "argv", ["canary", "--output", str(self.output)]), \
                patch.object(CANARY, "run", side_effect=RuntimeError(TOKEN)), contextlib.redirect_stderr(stderr):
            self.assertEqual(CANARY.main(), 1)
        self.assertNotIn(TOKEN, stderr.getvalue())
        self.assertIn("publication may have occurred", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
