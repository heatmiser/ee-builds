"""Offline Quay canary selection, publication and transport failure contracts."""
import base64
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.github/scripts'))
SPEC = importlib.util.spec_from_file_location('ci_quay_canary', ROOT / '.github/scripts/ci_quay_canary.py')
CANARY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CANARY)
COMMIT = 'a' * 40
IDENTITY = 'sha256:' + 'b' * 64
DIGEST = 'sha256:' + 'c' * 64
TOKEN = 'synthetic-quay-job-token:/+$42'
PASSWORD = 'synthetic-quay-password:/+$42'
PAYLOAD = 'quay.io/openshift-release-dev/ocp-release@sha256:' + 'd' * 64


class CanaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.event = self.work / 'event.json'
        self.event_data = {'repository': {'full_name': CANARY.REPOSITORY}, 'inputs': {
            'quay_canary': 'true', 'versions': CANARY.RELEASE, 'base_image': CANARY.BASE}}
        self.event.write_text(json.dumps(self.event_data))
        self.environment = dict(PATH='/usr/bin:/bin', RUNNER_TEMP=str(self.work),
                                GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_EVENT_PATH=str(self.event),
                                GITHUB_REPOSITORY=CANARY.REPOSITORY, GITHUB_SHA=COMMIT,
                                GITHUB_RUN_ID='123', GITHUB_RUN_ATTEMPT='1',
                                CI_SECRET_QUAY_USERNAME='s4v0', CI_SECRET_QUAY_PASSWORD=PASSWORD,
                                CI_SECRET_REDHAT_USERNAME='synthetic-redhat-user',
                                CI_SECRET_REDHAT_PASSWORD='synthetic-redhat-password',
                                CI_SECRET_GITHUB_TOKEN=TOKEN)
        self.env_patch = patch.dict(os.environ, self.environment, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.output = self.work / 'out'
        self.receipt = self.work / 'receipt.json'
        self.record = dict(schema_version=2, verified=True, selection='4.22.22', release='4.22.22',
                           stream='4.22', definition='dcm-ocp-ee-4.22',
                           mirror_root=CANARY.ee.configuration()['mirror_root'],
                           image='localhost/dcm-ocp-ee-4.22:22-' + COMMIT[:12] + '-123-1',
                           image_id=IDENTITY, tags=['22-' + COMMIT[:12] + '-123-1', '22'], pr='',
                           commit=COMMIT, run_id='123-1', base_image=CANARY.BASE,
                           archive_sha256={name: 'e'*64 for name in CANARY.ee.ARCHIVES},
                           release_image=PAYLOAD, verified_at='2026-12-02T00:00:00+00:00')
        self.receipt.write_text(json.dumps(self.record))
        self.calls = []

    def destination(self):
        return CANARY.REGISTRY + '/dcm-ocp-ee-4.22'

    def fake_publish(self, receipt, registry, *, unique_only=False):
        self.assertEqual((receipt, registry, unique_only), (self.receipt, CANARY.REGISTRY, True))
        self.calls.append(('publish', [], {}))
        record = dict(self.record, published_tags=[self.destination() + ':' + self.record['tags'][0]],
                      published_image=self.destination() + '@' + DIGEST)
        CANARY.ee.write_receipt(receipt, record)
        return record

    def source_revision(self, argv, cwd=None):
        self.assertEqual(argv, ['git', 'rev-parse', 'HEAD'])
        self.assertEqual(cwd, CANARY.ee.ROOT)
        self.calls.append(('source-revision', argv, {'cwd': cwd}))
        return COMMIT + '\n'

    def captured(self, stage, argv, private, **kwargs):
        self.calls.append((stage, argv, kwargs))
        value = ''
        if stage.startswith('store-'):
            value = str(private / ('graph' if stage.endswith('graphroot') else 'run'))
        elif stage == 'rootless': value = 'true'
        elif stage == 'tag-digests': value = json.dumps([self.destination() + '@' + DIGEST])
        elif stage == 'image-id': value = IDENTITY
        elif stage == 'runtime-installer':
            value = 'openshift-install 4.22.22\nrelease image ' + PAYLOAD + '\nrelease architecture amd64\n'
        elif stage == 'runtime-client': value = 'Client Version: 4.22.22\n'
        elif stage == 'labels': value = json.dumps({'ocp.version': '4.22.22'})
        if stage == 'login':
            (private / 'auth.json').write_text(PASSWORD)
        path = private / (stage + '.stdout')
        path.write_text(value)
        (private / (stage + '.stderr')).write_text('')
        return path

    def execute(self, **kwargs):
        with patch.object(CANARY.ee, 'execute', side_effect=self.source_revision), \
             patch.object(CANARY.ee, 'publish', side_effect=self.fake_publish), \
             patch('ci_registry_canary.shutil.which', return_value='/usr/bin/podman'), \
             patch.object(CANARY.ci, 'captured', side_effect=self.captured), \
             patch.object(CANARY.ci, 'inspect_oci', side_effect=kwargs.get('oci_error'), return_value=16):
            CANARY.run(self.receipt, self.output)

    def test_unique_publication_tag_resolution_and_digest_pull_use_separate_stores(self):
        self.execute()
        # Keep the real checked_operation allowlist: an unsupported source-check
        # label must fail before the mocked engine or publication is reached.
        self.assertEqual([stage for stage, _, _ in self.calls[:2]], ['source-revision', 'publish'])
        tag_pull = next(argv for stage, argv, _ in self.calls if stage == 'resolve-tag')
        digest_pull = next(argv for stage, argv, _ in self.calls if stage == 'pull-digest')
        self.assertEqual(tag_pull[-1], self.destination() + ':' + self.record['tags'][0])
        self.assertEqual(digest_pull[-1], self.destination() + '@' + DIGEST)
        for store in ('resolve-store', 'pull-store'):
            wrapper = (self.output / 'private' / store / 'bin/podman').read_text()
            self.assertIn(str(self.output / 'private' / store / 'graph'), wrapper)
            self.assertIn('--root', wrapper)
        runtime = [argv for stage, argv, _ in self.calls if stage.startswith('runtime-')]
        self.assertEqual(len(runtime), 2)
        self.assertTrue(all(IDENTITY in argv and '--network=none' in argv and '--pull=never' in argv for argv in runtime))
        public = self.output / 'public'
        self.assertEqual({p.name for p in public.iterdir()}, {'SUMMARY.json', 'SHA256SUMS'})
        summary = json.loads((public / 'SUMMARY.json').read_text())
        self.assertEqual(summary['status'], 'PASS')
        self.assertEqual(summary['tag'], tag_pull[-1])
        self.assertEqual(summary['shared_tags'], 'NOT_PUBLISHED')
        self.assertEqual((public / 'SHA256SUMS').read_text(), CANARY.ci.digest(public / 'SUMMARY.json') + '  SUMMARY.json\n')
        self.assertFalse(list((self.output / 'private').glob('**/auth.json')))
        for stage, argv, kwargs in self.calls:
            if stage == 'login':
                self.assertNotIn(PASSWORD, ' '.join(argv))
                self.assertEqual(kwargs['input'], (PASSWORD + '\n').encode())

    def test_dispatch_restrictions_fail_before_publication(self):
        for key, value in (('GITHUB_EVENT_NAME', 'push'), ('GITHUB_REPOSITORY', 'other/repo'),
                           ('GITHUB_RUN_ATTEMPT', '0'), ('GITHUB_SHA', 'bad'),
                           ('CI_SECRET_GITHUB_TOKEN', ''), ('CI_SECRET_QUAY_USERNAME', 'other')):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), \
                 patch.object(CANARY.ee, 'publish') as publish, self.assertRaises(Exception):
                CANARY.run(self.receipt, self.output)
            publish.assert_not_called()
            self.assertFalse(self.output.exists())
        for key, value in (('quay_canary', 'false'), ('versions', '4.22.22,5.0.1'),
                           ('base_image', 'quay.io/s4v0/dcm-base-ee:latest')):
            data = json.loads(json.dumps(self.event_data))
            data['inputs'][key] = value
            self.event.write_text(json.dumps(data))
            with self.subTest(key=key), self.assertRaises(Exception): CANARY.selection()

    def test_receipt_source_base_run_and_prepublished_mismatches_fail(self):
        for key, value in (('commit', 'f'*40), ('run_id', '124-1'), ('base_image', CANARY.BASE[:-1] + '5'),
                           ('published_tags', [self.destination() + ':22'])):
            self.receipt.write_text(json.dumps(dict(self.record, **{key: value})))
            with self.subTest(key=key), patch.object(CANARY.ee, 'publish') as publish, self.assertRaises(Exception):
                CANARY.run(self.receipt, self.output)
            publish.assert_not_called()

    def test_checkout_mismatch_blocks_publication(self):
        with patch.object(CANARY.ee, 'execute', return_value='f'*40) as execute, \
             patch.object(CANARY.ee, 'publish') as publish, self.assertRaisesRegex(Exception, 'checkout'):
            CANARY.run(self.receipt, self.output)
        execute.assert_called_once_with(['git', 'rev-parse', 'HEAD'], cwd=CANARY.ee.ROOT)
        publish.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_source_command_failure_blocks_publication_through_real_operation_validator(self):
        errors = (OSError(TOKEN), subprocess.CalledProcessError(17, ['git'], output=TOKEN, stderr=PASSWORD))
        for error in errors:
            with self.subTest(error_type=type(error).__name__), \
                 patch.object(CANARY.ee, 'execute', side_effect=error) as execute, \
                 patch.object(CANARY.ee, 'publish') as publish, \
                 self.assertRaisesRegex(CANARY.ee.PublicError, 'source revision:') as caught:
                CANARY.run(self.receipt, self.output)
            execute.assert_called_once_with(['git', 'rev-parse', 'HEAD'], cwd=CANARY.ee.ROOT)
            publish.assert_not_called()
            self.assertFalse(self.output.exists())
            self.assertNotIn(TOKEN, str(caught.exception))
            self.assertNotIn(PASSWORD, str(caught.exception))

    def test_wrong_publication_tag_or_digest_blocks_transport(self):
        for field, value in (('published_tags', [self.destination() + ':22']),
                             ('published_image', self.destination() + '@invalid')):
            self.fake_publish = lambda *args, **kwargs: dict(self.record,
                published_tags=[self.destination() + ':' + self.record['tags'][0]],
                published_image=self.destination() + '@' + DIGEST) | {field: value}
            with self.subTest(field=field), self.assertRaises(Exception): self.execute()
            self.assertFalse(any(s == 'resolve-tag' for s, _, _ in self.calls))
            self.assertFalse((self.output / 'public').exists())
            # Each failure leaves private evidence; use another fresh result path.
            self.output = self.work / ('out-' + field)

    def test_remote_tag_digest_mismatch_blocks_digest_pull(self):
        original = self.captured
        def mismatch(stage, argv, private, **kwargs):
            path = original(stage, argv, private, **kwargs)
            if stage == 'tag-digests': path.write_text(json.dumps([self.destination() + '@sha256:' + 'f'*64]))
            return path
        self.captured = mismatch
        with self.assertRaisesRegex(Exception, 'Remote tag digest'): self.execute()
        self.assertFalse(any(s == 'pull-digest' for s, _, _ in self.calls))
        self.assertFalse(list((self.output / 'private').glob('**/auth.json')))

    def test_pulled_identity_mismatch_blocks_runtime(self):
        original = self.captured
        def mismatch(stage, argv, private, **kwargs):
            path = original(stage, argv, private, **kwargs)
            if stage == 'image-id': path.write_text('sha256:' + 'f'*64)
            return path
        self.captured = mismatch
        with self.assertRaisesRegex(Exception, 'Pulled image differs'): self.execute()
        self.assertFalse(any(s.startswith('runtime-') for s, _, _ in self.calls))
        self.assertFalse((self.output / 'public').exists())

    def test_pull_failure_cleans_auth_and_restores_path(self):
        original = self.captured
        def failed(stage, argv, private, **kwargs):
            if stage == 'pull-digest': raise RuntimeError(TOKEN)
            return original(stage, argv, private, **kwargs)
        self.captured = failed
        with self.assertRaises(RuntimeError): self.execute()
        self.assertEqual(os.environ['PATH'], self.environment['PATH'])
        self.assertFalse(list((self.output / 'private').glob('**/auth.json')))
        self.assertFalse((self.output / 'public').exists())

    def test_wrong_tools_payload_or_labels_blocks_summary(self):
        original = self.captured
        for target, value in (('runtime-client', 'Client Version: 5.0.1'),
                               ('runtime-installer', 'openshift-install 4.22.22\nrelease image wrong\nrelease architecture amd64\n'),
                               ('labels', '{"ocp.version":"4.22.22","quay.expires-after":"1h"}')):
            def mismatch(stage, argv, private, **kwargs):
                path = original(stage, argv, private, **kwargs)
                if stage == target: path.write_text(value)
                return path
            self.captured = mismatch
            with self.subTest(stage=target), self.assertRaises(Exception): self.execute()
            self.assertFalse((self.output / 'public').exists())
            self.receipt.write_text(json.dumps(self.record))
            self.output = self.work / ('out-' + target)

    def test_all_layer_scan_failure_blocks_summary(self):
        with self.assertRaisesRegex(Exception, 'synthetic scan rejection'):
            self.execute(oci_error=CANARY.ci.PublicError('synthetic scan rejection'))
        self.assertFalse((self.output / 'public').exists())
        self.assertFalse(list((self.output / 'private').glob('**/auth.json')))

    def test_encoded_credential_in_diagnostics_blocks_summary(self):
        original = self.captured
        def leaked(stage, argv, private, **kwargs):
            path = original(stage, argv, private, **kwargs)
            if stage == 'image-id':
                (private / 'pull-digest.stderr').write_bytes(base64.b64encode(TOKEN.encode()))
            return path
        self.captured = leaked
        with self.assertRaisesRegex(Exception, 'Known credential'): self.execute()
        self.assertFalse((self.output / 'public').exists())

    def test_child_environment_contains_no_workflow_credentials(self):
        child = CANARY.ci.child_env(self.work)
        self.assertFalse(any(k.startswith('CI_SECRET_') for k in child))
        self.assertNotIn('GITHUB_TOKEN', child)
        self.assertNotIn('REGISTRY_PASSWORD', child)

    def test_cli_failure_suppresses_exception_and_warns_partial_publication(self):
        error = io.StringIO()
        with patch.object(sys, 'argv', ['quay', '--receipt', str(self.receipt), '--output', str(self.output)]), \
             patch.object(CANARY, 'run', side_effect=RuntimeError(PASSWORD)), contextlib.redirect_stderr(error):
            self.assertEqual(CANARY.main(), 1)
        self.assertNotIn(PASSWORD, error.getvalue())
        self.assertIn('publication may have occurred', error.getvalue())

    def test_validation_only_requires_no_credentials_and_never_publishes(self):
        with patch.object(sys, 'argv', ['quay', '--validate-only']), \
             patch.dict(os.environ, {'CI_SECRET_QUAY_PASSWORD': ''}), \
             patch.object(CANARY.ee, 'publish') as publish, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(CANARY.main(), 0)
            publish.assert_not_called()


if __name__ == '__main__':
    unittest.main()
