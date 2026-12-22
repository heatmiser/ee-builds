"""Offline image release contracts; registry and engine commands are mocked."""
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.github/scripts'))
import ci_image_release as release
from test_ci_publication import oci_fixture

COMMIT = 'a' * 40
DIGEST = 'sha256:' + 'd' * 64
PASSWORD = 'synthetic-release-password:/+$42'
TOKEN = 'synthetic-release-job-token:/+$42'


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.event = self.work / 'event.json'
        self.event_data = {'repository': {'full_name': release.REPOSITORY}, 'inputs': {
            'publish_image': 'true', 'image_name': release.PROJECT}}
        self.write_event()
        self.environment = dict(PATH='/usr/bin:/bin', RUNNER_TEMP=str(self.work),
            GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_EVENT_PATH=str(self.event),
            GITHUB_REF='refs/heads/main', GITHUB_REPOSITORY=release.REPOSITORY, GITHUB_SHA=COMMIT,
            GITHUB_RUN_ID='123', GITHUB_RUN_ATTEMPT='2', CI_SECRET_QUAY_USERNAME='s4v0',
            CI_SECRET_QUAY_PASSWORD=PASSWORD, CI_SECRET_GITHUB_TOKEN=TOKEN,
            REGISTRY_USERNAME='s4v0', REGISTRY_PASSWORD=PASSWORD)
        environment = patch.dict(os.environ, self.environment, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.fixture = self.work / 'fixture'
        self.identity = oci_fixture(self.fixture)
        self.build = self.work / ('plain-image-' + release.PROJECT)
        self.output = self.work / 'release'
        self.calls = []
        self.failure_stage = self.leak_stage = self.mismatch_stage = None
        engine = patch.object(release.ci, 'captured', side_effect=self.captured)
        engine.start()
        self.addCleanup(engine.stop)
        with patch.object(release.ci.ci_report, 'generate', return_value=0):
            self.record = release.ci.build(release.PROJECT, 'production', self.build)
        self.calls.clear()
        which = patch('ci_registry_canary.shutil.which', return_value='/usr/bin/podman')
        which.start()
        self.addCleanup(which.stop)

    def write_event(self):
        self.event.write_text(json.dumps(self.event_data))

    def captured(self, stage, argv, private, **kwargs):
        self.calls.append((stage, argv, private, kwargs))
        if stage == self.failure_stage:
            raise RuntimeError(PASSWORD)
        value = ''
        if stage == 'source':
            value = COMMIT
        elif stage == 'release-head':
            value = COMMIT + '\trefs/heads/main'
        elif stage == 'image-id':
            value = self.identity
        elif stage.startswith('store-'):
            value = str(private / ('graph' if stage.endswith('graphroot') else 'run'))
        elif stage == 'rootless':
            value = 'true'
        elif stage.startswith('tag-digests-'):
            value = json.dumps([release.DESTINATION + '@' + DIGEST])
        if stage == self.mismatch_stage:
            value = ('sha256:' + 'f' * 64 if stage == 'image-id'
                     else json.dumps([release.DESTINATION + '@sha256:' + 'f' * 64]))
        path = private / (stage + '.stdout')
        path.write_text(value)
        (private / (stage + '.stderr')).write_bytes(
            base64.b64encode(TOKEN.encode()) if stage == self.leak_stage else b'')
        if stage == 'login':
            (private / 'auth.json').write_text(PASSWORD)
        if stage.startswith('push-'):
            Path(argv[argv.index('--digestfile') + 1]).write_text(DIGEST)
        if stage == 'export':
            shutil.copytree(self.fixture, Path(argv[argv.index('--output') + 1]))
        return path

    def execute(self):
        release.run(self.build, self.output)

    def assert_unpublished(self):
        self.assertFalse(any(stage.startswith('push-') for stage, *_ in self.calls))

    def assert_failed_cleanly(self):
        self.assertFalse((self.output / 'public').exists())
        for directory in (self.output / 'private', self.output / 'private/resolve-store',
                          self.output / 'private/pull-store', self.build / 'private/publication'):
            self.assertFalse((directory / 'auth.json').exists())

    def rebind_receipt(self):
        public = self.build / 'public'
        (public / 'receipt.json').write_text(json.dumps(self.record))
        path = self.build / 'private/inspection.json'
        state = json.loads(path.read_text())
        state['public'] = release.ci.tree_digest(public)
        path.write_text(json.dumps(state))

    def test_release_uses_real_publisher_and_two_fresh_stores(self):
        self.execute()
        pushes = [argv for stage, argv, *_ in self.calls if stage.startswith('push-')]
        tags = [release.DESTINATION + ':latest', release.DESTINATION + ':' + COMMIT]
        self.assertEqual([a[-1] for a in pushes], ['docker://' + t for t in tags])
        self.assertTrue(all(a[-2] == self.identity for a in pushes))
        pulls = [(argv[-1], private.name) for stage, argv, private, _ in self.calls
                 if stage.startswith('resolve-tag-') or stage == 'pull-digest']
        self.assertEqual(pulls, [(tags[0], 'resolve-store'), (tags[1], 'resolve-store'),
                                 (release.DESTINATION + '@' + DIGEST, 'pull-store')])
        publisher_calls = [(stage, kwargs) for stage, _, private, kwargs in self.calls
                           if private == self.build / 'private/publication' and stage != 'source']
        self.assertEqual([stage for stage, _ in publisher_calls], ['image-id', 'login', 'push-0', 'push-1'])
        self.assertTrue(all(kwargs.get('home') == self.build / 'private/home' for _, kwargs in publisher_calls))
        for name in ('resolve-store', 'pull-store'):
            wrapper = (self.output / 'private' / name / 'bin/podman').read_text()
            self.assertIn('--root', wrapper)
            self.assertIn(str(self.output / 'private' / name / 'graph'), wrapper)
        self.assertEqual(os.environ['PATH'], self.environment['PATH'])
        public = self.output / 'public'
        self.assertEqual({p.name for p in public.iterdir()}, {'SUMMARY.json', 'SHA256SUMS'})
        summary = json.loads((public / 'SUMMARY.json').read_text())
        self.assertEqual((summary['status'], summary['source_commit'], summary['run_id'], summary['run_attempt']),
                         ('PASS', COMMIT, '123', '2'))
        self.assertEqual((summary['tags'], summary['reference'], summary['image_layers']),
                         (tags, release.DESTINATION + '@' + DIGEST, 1))
        self.assertEqual((public / 'SHA256SUMS').read_text(),
                         release.ci.digest(public / 'SUMMARY.json') + '  SUMMARY.json\n')
        for directory in (self.output / 'private', self.output / 'private/resolve-store',
                          self.output / 'private/pull-store', self.build / 'private/publication'):
            self.assertFalse((directory / 'auth.json').exists())

    def test_wrong_event_ref_repo_identity_rejected_before_publication(self):
        for key, value in (('GITHUB_EVENT_NAME', 'pull_request'), ('GITHUB_REF', 'refs/heads/devel'),
                           ('GITHUB_REPOSITORY', 'other/ee-builds'), ('GITHUB_SHA', 'bad'),
                           ('GITHUB_RUN_ID', '0'), ('GITHUB_RUN_ATTEMPT', 'bad')):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), self.assertRaises(Exception):
                self.execute()
        self.assert_unpublished()
        self.assertFalse(self.output.exists())

    def test_event_repository_mismatch_rejected(self):
        self.event_data['repository']['full_name'] = 'other/ee-builds'
        self.write_event()
        with self.assertRaises(Exception):
            self.execute()
        self.assert_unpublished()

    def test_other_images_all_and_false_opt_in_rejected(self):
        for selected in ('all', *[p for p in release.ci.IMAGES if p not in release.PROJECTS]):
            self.event_data['inputs']['image_name'] = selected
            self.write_event()
            with self.subTest(selected=selected), self.assertRaises(Exception):
                release.selection(optional=True)
        self.event_data['inputs'] = {'publish_image': 'false', 'image_name': release.PROJECT}
        self.write_event()
        self.assertIsNone(release.selection(optional=True))
        with self.assertRaises(Exception):
            self.execute()
        self.assert_unpublished()

    def push_event(self):
        os.environ['GITHUB_EVENT_NAME'] = 'push'
        self.event_data = {'repository': {'full_name': release.REPOSITORY},
                           'before': 'b' * 40, 'after': COMMIT}
        self.write_event()

    def test_manual_build_only_passes_early_gate_without_secrets(self):
        self.event_data['inputs'] = {}
        self.write_event()
        with patch.dict(os.environ, {'CI_SECRET_QUAY_PASSWORD': ''}):
            self.assertIsNone(release.selection(optional=True))
        self.assert_unpublished()

    def test_main_push_selects_release_and_runs_all_verification(self):
        self.push_event()
        self.assertEqual(release.selection(optional=True)['commit'], COMMIT)
        self.execute()
        summary = json.loads((self.output / 'public/SUMMARY.json').read_text())
        self.assertEqual(summary['status'], 'PASS')
        self.assertEqual(len([s for s, *_ in self.calls if s.startswith('push-')]), 2)

    def test_push_bad_after_repo_ref_and_injected_inputs_block(self):
        self.push_event()
        for key, value in (('after', 'c' * 40), ('inputs', {'publish_image': 'true'}),
                           ('repository', {'full_name': 'other/ee-builds'})):
            original = self.event_data.copy()
            self.event_data[key] = value
            self.write_event()
            with self.subTest(key=key), self.assertRaises(Exception):
                release.selection(optional=True)
            self.event_data = original
        self.write_event()
        with patch.dict(os.environ, {'GITHUB_REF': 'refs/heads/topic'}), self.assertRaises(Exception):
            release.selection(optional=True)
        self.assert_unpublished()

    def test_stale_or_unavailable_main_blocks_before_registry_login(self):
        original = self.captured
        for response in ('c' * 40 + '\trefs/heads/main', '', COMMIT + '\trefs/heads/other'):
            def captured(stage, argv, private, **kwargs):
                path = original(stage, argv, private, **kwargs)
                if stage == 'release-head':
                    path.write_text(response)
                return path
            with self.subTest(response=response), patch.object(release.ci, 'captured', side_effect=captured), \
                    self.assertRaisesRegex(release.ci.PublicError, 'current main'):
                self.execute()
            self.assert_unpublished()
            self.assertFalse(any(stage == 'login' for stage, *_ in self.calls))
            shutil.rmtree(self.output)
        self.failure_stage = 'release-head'
        with self.assertRaises(RuntimeError):
            self.execute()
        self.assert_unpublished()

    def test_malformed_opt_in_is_not_truthy(self):
        for value in (True, 1, 'TRUE', 'yes', None):
            self.event_data['inputs']['publish_image'] = value
            self.write_event()
            with self.subTest(value=value), self.assertRaises(Exception):
                release.selection(optional=True)

    def test_missing_credentials_wrong_namespace_and_alias_mismatch_block(self):
        for key, value in (('CI_SECRET_GITHUB_TOKEN', ''), ('CI_SECRET_QUAY_PASSWORD', ''),
                           ('CI_SECRET_QUAY_USERNAME', 'other'), ('REGISTRY_PASSWORD', 'different'),
                           ('REGISTRY_USERNAME', 'other')):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), self.assertRaises(Exception):
                self.execute()
        self.assert_unpublished()

    def test_other_build_path_and_receipt_source_rejected(self):
        with self.assertRaises(Exception):
            release.run(self.work / 'other', self.output)
        self.record['source_commit'] = 'f' * 40
        self.rebind_receipt()
        with self.assertRaises(Exception):
            self.execute()
        self.assert_unpublished()

    def test_tampered_inspection_blocks_real_publisher_before_login(self):
        (self.build / 'private/payloads/extra').write_text('changed')
        with self.assertRaisesRegex(Exception, 'changed'):
            self.execute()
        self.assert_unpublished()
        self.assertFalse(any(stage == 'login' for stage, *_ in self.calls))
        self.assert_failed_cleanly()

    def test_source_checkout_mismatch_blocks_push(self):
        original = self.captured
        def mismatch(stage, argv, private, **kwargs):
            path = original(stage, argv, private, **kwargs)
            if stage == 'source':
                path.write_text('f' * 40)
            return path
        with patch.object(release.ci, 'captured', side_effect=mismatch), self.assertRaises(Exception):
            self.execute()
        self.assert_unpublished()
        self.assert_failed_cleanly()

    def test_each_remote_tag_mismatch_blocks_digest_pull(self):
        for index in range(2):
            with self.subTest(tag=index):
                self.mismatch_stage = 'tag-digests-' + str(index)
                with self.assertRaisesRegex(Exception, 'Remote tag digest'):
                    self.execute()
                self.assertFalse(any(stage == 'pull-digest' for stage, *_ in self.calls))
                self.assert_failed_cleanly()
                self.output = self.work / ('next-' + str(index))
                shutil.rmtree(self.build / 'private/publication')
                self.calls.clear()

    def test_pulled_config_mismatch_blocks_runtime(self):
        original = self.captured
        def mismatch(stage, argv, private, **kwargs):
            path = original(stage, argv, private, **kwargs)
            if stage == 'image-id' and private.name == 'pull-store':
                path.write_text('sha256:' + 'f' * 64)
            return path
        with patch.object(release.ci, 'captured', side_effect=mismatch), self.assertRaisesRegex(Exception, 'Pulled image'):
            self.execute()
        self.assertFalse(any(stage.startswith('runtime-') for stage, *_ in self.calls))
        self.assert_failed_cleanly()

    def test_layer_count_mismatch_blocks_summary(self):
        self.record['image_layers'] = 2
        self.rebind_receipt()
        with self.assertRaisesRegex(Exception, 'layer count'):
            self.execute()
        self.assert_failed_cleanly()

    def test_runtime_uses_digest_identity_no_network_and_headless_flags(self):
        self.execute()
        commands = [argv for stage, argv, *_ in self.calls if stage.startswith('runtime-')]
        self.assertEqual(len(commands), 2)
        for argv in commands:
            for required in (self.identity, '--network=none', '--pull=never',
                             'AGY_HEADLESS=1', 'AGY_TRUST_WORKSPACE=true'):
                self.assertIn(required, argv)
        self.assertEqual(commands[0][-4:], ['--entrypoint', 'agy', self.identity, '--version'])
        self.assertEqual(commands[1][-1], release.ci.ci_report.TOOL_CHECK)

    def test_partial_second_push_failure_retains_first_push_evidence(self):
        self.failure_stage = 'push-1'
        with self.assertRaises(RuntimeError):
            self.execute()
        published = json.loads((self.build / 'private/publication/published.json').read_text())
        self.assertEqual(published['tags'], [release.DESTINATION + ':latest'])
        self.assertTrue((self.output / 'private/intent.json').is_file())
        self.assert_failed_cleanly()

    def test_runtime_pull_and_login_failures_clean_auth_and_restore_path(self):
        for stage in ('pull-digest', 'runtime-agy', 'runtime-tools', 'login'):
            with self.subTest(stage=stage):
                self.failure_stage = stage
                with self.assertRaises(RuntimeError):
                    self.execute()
                self.assert_failed_cleanly()
                self.assertEqual(os.environ['PATH'], self.environment['PATH'])
                self.output = self.work / ('failed-' + stage)
                shutil.rmtree(self.build / 'private/publication')

    def test_all_layer_inspection_failure_blocks_summary(self):
        with patch.object(release.ci, 'inspect_oci', side_effect=ValueError(TOKEN)), self.assertRaises(ValueError):
            self.execute()
        self.assert_failed_cleanly()

    def test_encoded_credential_in_publisher_or_pull_diagnostics_blocks_summary(self):
        for stage in ('push-0', 'pull-digest'):
            self.leak_stage = stage
            with self.subTest(stage=stage), self.assertRaisesRegex(Exception, 'Known credential'):
                self.execute()
            self.assert_failed_cleanly()
            self.output = self.work / ('leaked-' + stage)
            shutil.rmtree(self.build / 'private/publication')

    def test_secret_in_public_metadata_is_rejected_before_public_directory(self):
        # A short synthetic token embedded in an otherwise valid public digest
        # must still fail the public-byte gate, even when no diagnostic contains it.
        with patch.dict(os.environ, {'CI_SECRET_GITHUB_TOKEN': 'dddddddddddddddd'}), self.assertRaises(Exception):
            self.execute()
        self.assert_failed_cleanly()

    def test_child_environment_never_forwards_registry_or_job_inputs(self):
        env = release.ci.child_env(self.work)
        self.assertFalse(any(k.startswith('CI_SECRET_') for k in env))
        self.assertNotIn('REGISTRY_PASSWORD', env)
        self.assertNotIn('GITHUB_TOKEN', env)
        self.assertEqual(set(k for k in os.environ if k.startswith('CI_SECRET_')),
                         {'CI_SECRET_QUAY_USERNAME', 'CI_SECRET_QUAY_PASSWORD', 'CI_SECRET_GITHUB_TOKEN'})
        self.execute()
        for stage, argv, _, kwargs in self.calls:
            self.assertNotIn(PASSWORD, ' '.join(argv))
            self.assertNotIn(TOKEN, ' '.join(argv))
            if stage == 'login':
                self.assertEqual(kwargs['input'], (PASSWORD + '\n').encode())
                self.assertIn('--password-stdin', argv)

    def test_cli_suppresses_raw_errors_and_warns_possible_publication(self):
        error = io.StringIO()
        with patch.object(sys, 'argv', ['release', '--build-output', str(self.build), '--output', str(self.output)]), \
             patch.object(release, 'run', side_effect=RuntimeError(PASSWORD)), contextlib.redirect_stderr(error):
            self.assertEqual(release.main(), 1)
        self.assertNotIn(PASSWORD, error.getvalue())
        self.assertIn('publication may have occurred', error.getvalue())

    def test_failure_metadata_is_revalidated_and_never_formats_arbitrary_values(self):
        error = release.ci.CapturedFailure(PASSWORD, operation="push-0",
                                          category="authentication-rejected", exit_status=125)
        self.assertEqual(release.failure_metadata(error, "publication"), {
            "phase": "publication", "operation": "push-0", "category": "authentication-rejected",
            "exit_status": 125, "reason": "unknown"})
        for value in (PASSWORD, [], {}, True):
            error.operation = error.category = error.exit_status = value
            result = release.failure_metadata(error, value)
            self.assertEqual(result, dict(phase="unknown", operation="unknown", category="operation-failed",
                                          exit_status=None, reason="unknown"))
        self.assertEqual(release.failure_metadata(release.ci.PublicError(
            "Inspected image or public evidence changed; publication denied"), "publication")["reason"],
            "inspection-binding-changed")
        self.assertNotIn(PASSWORD, json.dumps(release.failure_metadata(RuntimeError(PASSWORD), "runtime")))

    def test_live_control_flow_identifies_failure_phase_and_suppresses_poisoned_details(self):
        self.mismatch_stage = "tag-digests-0"
        diagnostic = {}
        with self.assertRaises(release.ci.PublicError) as caught:
            release.run(self.build, self.output, diagnostic=diagnostic)
        self.assertEqual(diagnostic["phase"], "tag-resolution")
        self.assertEqual(release.failure_metadata(caught.exception, diagnostic["phase"])["reason"],
                         "remote-digest-mismatch")
        error = io.StringIO()
        with patch.object(sys, "argv", ["release", "--build-output", str(self.build), "--output", str(self.output)]), \
             patch.object(release, "run", side_effect=release.ci.CapturedFailure(
                 PASSWORD, operation="push-0", category="authentication-rejected", exit_status=125)), \
             contextlib.redirect_stderr(error):
            self.assertEqual(release.main(), 1)
        self.assertIn('"operation": "push-0"', error.getvalue())
        self.assertNotIn(PASSWORD, error.getvalue())
        # Even allowlisted metadata is withheld when it matches a supplied secret.
        error = io.StringIO()
        with patch.dict(os.environ, CI_SECRET_GITHUB_TOKEN="authentication-rejected"), \
             patch.object(sys, "argv", ["release", "--build-output", str(self.build), "--output", str(self.output)]), \
             patch.object(release, "run", side_effect=release.ci.CapturedFailure(
                 PASSWORD, operation="push-0", category="authentication-rejected", exit_status=125)), \
             contextlib.redirect_stderr(error):
            self.assertEqual(release.main(), 1)
        self.assertNotIn("authentication-rejected", error.getvalue())

    def test_early_cli_validation_never_calls_publisher(self):
        with patch.object(sys, 'argv', ['release', '--check-request']), \
             patch.object(release.ci, 'publish') as publish, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(release.main(), 0)
        publish.assert_not_called()

    def test_single_image_workflows_select_via_project_fallback(self):
        # Per-image push workflows carry no image_name input; the fixed
        # --project argument supplies the manual release selection.
        for image in ('codex-ai-helpers', 'gemini-ai-helpers', 'opencode-ai-helpers'):
            self.event_data['inputs'] = {'publish_image': 'true'}
            self.write_event()
            with self.subTest(image=image):
                self.assertIsNotNone(release.selection(project=image))
                with self.assertRaises(release.ci.PublicError):
                    release.selection()
        self.event_data['inputs'] = {'publish_image': 'true', 'image_name': release.PROJECT}
        self.write_event()
        with self.assertRaises(release.ci.PublicError):
            release.selection(project='codex-ai-helpers')

    def test_runtime_uses_each_projects_cli_binary_from_image_yaml(self):
        calls = []
        with patch.object(release.ci, 'captured',
                          side_effect=lambda stage, argv, *a, **k: calls.append((stage, argv))):
            for image, binary in (('codex-ai-helpers', 'codex'), ('gemini-ai-helpers', 'gemini'),
                                  ('opencode-ai-helpers', 'opencode')):
                calls.clear()
                release.runtime('sha256:' + 'a' * 64, self.work, project=image)
                self.assertEqual([s for s, _ in calls], ['runtime-' + binary, 'runtime-tools'])
                entrypoint = calls[0][1][calls[0][1].index('--entrypoint') + 1]
                self.assertEqual((entrypoint, calls[0][1][-1]), (binary, '--version'))
                self.assertNotIn('AGY_HEADLESS=1', calls[0][1])
            calls.clear()
            release.runtime('sha256:' + 'a' * 64, self.work, project='antigravity-ai-helpers')
            self.assertEqual([s for s, _ in calls], ['runtime-agy', 'runtime-tools'])
            self.assertIn('AGY_HEADLESS=1', calls[0][1])
        with patch.object(release.ci, 'captured',
                          side_effect=lambda stage, argv, *a, **k: calls.append((stage, argv))), \
                self.assertRaises(release.ci.PublicError):
            release.runtime('sha256:' + 'a' * 64, self.work, project='k8s-launch-kit')

    def test_preso_project_allowlisted_with_runtime_preso_and_other_images_rejected(self):
        self.event_data['inputs'] = {'publish_image': 'true', 'image_name': 'antigravity-preso-helpers'}
        self.write_event()
        self.assertIsNotNone(release.selection(project='antigravity-preso-helpers'))
        with self.assertRaises(release.ci.PublicError):
            release.selection(project='codex-ai-helpers')
        calls = []
        with patch.object(release.ci, 'captured', side_effect=lambda stage, argv, *a, **k: calls.append((stage, argv))):
            release.runtime('sha256:' + 'a' * 64, self.work, project='antigravity-preso-helpers')
        self.assertEqual([s for s, _ in calls], ['runtime-agy', 'runtime-tools', 'runtime-preso'])
        self.assertIn('/usr/local/bin/preso-smoke-check.sh', calls[2][1])


class WorkflowTests(unittest.TestCase):
    PUBLISHING_WORKFLOWS = ("push-antigravity.yml", "push-codex-ai-helpers.yml",
                            "push-gemini-ai-helpers.yml", "push-opencode-ai-helpers.yml")

    def test_release_artifact_exact_paths_and_offline_path_filters(self):
        for filename in self.PUBLISHING_WORKFLOWS:
            with self.subTest(workflow=filename):
                workflow = yaml.load((ROOT / '.github/workflows' / filename).read_text(), Loader=yaml.BaseLoader)
                job = workflow['jobs']['build-image']
                publisher = next(s for s in job['steps'] if s.get('id') == 'release')
                self.assertEqual(publisher['timeout-minutes'], '30')
                self.assertEqual(set(publisher['env']), {'CI_SECRET_GITHUB_TOKEN', 'CI_SECRET_QUAY_PASSWORD',
                                                         'CI_SECRET_QUAY_USERNAME', 'IMAGE_PROJECT',
                                                         'REGISTRY_USERNAME', 'REGISTRY_PASSWORD'})
                upload = next(s for s in job['steps'] if s.get('name') == 'Upload verified release identity')
                self.assertEqual({p.rsplit('/', 1)[-1] for p in upload['with']['path'].splitlines()},
                                 {'SUMMARY.json', 'SHA256SUMS'})
                self.assertIn("steps.release.outcome == 'success'", upload['if'])
                self.assertNotIn('*', upload['with']['path'])
        offline = yaml.load((ROOT / '.github/workflows/test-ocp-ee.yml').read_text(), Loader=yaml.BaseLoader)
        paths = offline['on']['pull_request']['paths']
        self.assertIn('.github/scripts/ci_image_release.py', paths)
        self.assertIn('tests/test_ci_image_release.py', paths)


if __name__ == '__main__':
    unittest.main()
