"""Synthetic, offline CI manifest-access containment and subprocess contracts."""
import base64
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.github/scripts'))
SPEC = importlib.util.spec_from_file_location('ci_redhat_base_access', ROOT / '.github/scripts/ci_redhat_base_access.py')
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)
USER = 'synthetic-redhat-user:/+42'
PASSWORD = 'synthetic-redhat-password:/+$42'


def manifest(media='application/vnd.oci.image.index.v1+json'):
    descriptor = {'digest': 'sha256:' + 'a' * 64, 'size': 123}
    record = {'schemaVersion': 2, 'mediaType': media}
    if media in {'application/vnd.oci.image.index.v1+json',
                 'application/vnd.docker.distribution.manifest.list.v2+json'}:
        record['manifests'] = [descriptor]
    else:
        record.update(config=descriptor, layers=[descriptor])
    return json.dumps(record).encode()


class RedHatBaseAccessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.event = self.root / 'event.json'
        self.event_data = {'repository': {'full_name': probe.REPOSITORY}, 'ref': 'main',
                           'inputs': {'confirm_access': 'true'}}
        self.event.write_text(json.dumps(self.event_data))
        self.commit = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD']).decode().strip()
        self.values = {'CI_SECRET_REDHAT_USERNAME': USER, 'CI_SECRET_REDHAT_PASSWORD': PASSWORD}
        self.environment = dict(self.values, PATH=os.environ['PATH'], RUNNER_TEMP=str(self.root),
                                GITHUB_ACTIONS='true', RUNNER_OS='Linux',
                                GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_EVENT_PATH=str(self.event),
                                GITHUB_REPOSITORY=probe.REPOSITORY, GITHUB_REF='refs/heads/main',
                                GITHUB_WORKFLOW_REF=probe.REPOSITORY + '/' + probe.WORKFLOW + '@refs/heads/main',
                                GITHUB_WORKFLOW_SHA=self.commit, GITHUB_SHA=self.commit,
                                GITHUB_RUN_ID='123', GITHUB_RUN_ATTEMPT='1')
        env_patch = patch.dict(os.environ, self.environment, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.identity = dict(source_commit=self.commit, run_id='123', run_attempt='1')
        self.forbidden = probe.guard.patterns(self.values)
        self.private, self.public = probe.paths(self.identity)

    def test_real_source_validation_and_dispatch_identity(self):
        self.assertEqual(probe.selection(), self.identity)
        probe.check_source(self.forbidden)
        self.event_data['ref'] = 'refs/heads/main'
        self.event.write_text(json.dumps(self.event_data))
        self.assertEqual(probe.selection(), self.identity)
        with patch.dict(os.environ, {'GITHUB_SHA': 'f' * 40}):
            with self.assertRaises(ValueError):
                probe.check_source(self.forbidden)

    def test_other_events_repositories_branches_and_unbound_sources_rejected(self):
        cases = {'GITHUB_ACTIONS': 'false', 'RUNNER_OS': 'Windows', 'GITHUB_EVENT_NAME': 'pull_request',
                 'GITHUB_REPOSITORY': 'someone/ee-builds', 'GITHUB_REF': 'refs/heads/topic',
                 'GITHUB_WORKFLOW_REF': 'other-workflow', 'GITHUB_WORKFLOW_SHA': 'f' * 40,
                 'GITHUB_SHA': 'not-a-commit', 'GITHUB_RUN_ID': '../123', 'GITHUB_RUN_ATTEMPT': '0'}
        for name, value in cases.items():
            with self.subTest(name=name), patch.dict(os.environ, {name: value}):
                with self.assertRaises(ValueError):
                    probe.selection()
        for inputs in ({}, {'confirm_access': 'false'}, {'confirm_access': True},
                       {'confirm_access': 'true', 'image': 'other'}):
            with self.subTest(inputs=inputs):
                self.event_data['inputs'] = inputs
                self.event.write_text(json.dumps(self.event_data))
                with self.assertRaises(ValueError):
                    probe.selection()

    def test_duplicate_oversized_and_wrong_event_payloads_rejected(self):
        cases = (b'{"inputs":{},"inputs":{}}', b'[]', b' ' * (128 * 1024 + 1),
                 json.dumps(dict(self.event_data, ref='topic')).encode(),
                 json.dumps(dict(self.event_data, repository={'full_name': 'other/repo'})).encode())
        for data in cases:
            with self.subTest(length=len(data)):
                self.event.write_bytes(data)
                with self.assertRaises((ValueError, TypeError)):
                    probe.selection()

    def test_required_deploy_pair_only_and_no_sa_fallback(self):
        with patch.dict(os.environ, {'CI_SECRET_REDHAT_SA_PASSWORD': 'unused', 'REDHAT_PASSWORD': 'unused'}):
            self.assertEqual(probe.credentials(), self.values)
            del os.environ['CI_SECRET_REDHAT_PASSWORD']
            with self.assertRaises(ValueError):
                probe.credentials()
        for value in ('', 'a\nb', 'a\rb', 'a\0b', 'a' * 65537):
            with self.subTest(length=len(value)), patch.object(probe.os, 'environ', dict(os.environ, CI_SECRET_REDHAT_PASSWORD=value)):
                with self.assertRaises(ValueError):
                    probe.credentials()

    def test_private_path_contract_and_symlink_rejection(self):
        self.assertEqual(self.private.name, 'ee-redhat-base-private-123-1')
        self.assertEqual(self.public.name, 'ee-redhat-base-public-123-1')
        linked = self.root / 'linked'
        linked.symlink_to(self.root, target_is_directory=True)
        with patch.dict(os.environ, {'RUNNER_TEMP': str(linked)}):
            with self.assertRaises(ValueError):
                probe.paths(self.identity)
        with patch.dict(os.environ, {'RUNNER_TEMP': 'relative'}):
            with self.assertRaises(ValueError):
                probe.paths(self.identity)

    def test_exact_command_and_minimal_child_environment(self):
        expected = ['/synthetic/podman', '--remote=false', '--root', str(self.private / 'graph'),
                    '--runroot', str(self.private / 'run'), '--storage-driver', 'vfs', '--events-backend', 'none',
                    'manifest', 'inspect', '--authfile', str(self.private / 'ee-auth-redhat-base.json'),
                    '--tls-verify=true', probe.IMAGE]
        self.assertEqual(probe.command('/synthetic/podman', self.private), expected)
        with patch.dict(os.environ, {'REGISTRY_USERNAME': USER, 'REGISTRY_PASSWORD': PASSWORD,
                                    'CONTAINER_HOST': 'ssh://unintended', 'HTTPS_PROXY': 'unintended',
                                    'GITHUB_TOKEN': 'synthetic-job-token'}):
            child = probe.child_env(self.private)
        self.assertEqual(set(child), {'PATH', 'HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME',
                                      'XDG_RUNTIME_DIR', 'REGISTRY_AUTH_FILE'})
        self.assertNotIn(USER, str(child) + str(expected))
        self.assertNotIn(PASSWORD, str(child) + str(expected))

    def test_real_auth_helper_modes_restoration_and_cleanup(self):
        def execute(argv, env):
            path = self.private / 'ee-auth-redhat-base.json'
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.private.stat().st_mode), 0o700)
            self.assertEqual(json.loads(path.read_bytes()), {'auths': {'registry.redhat.io': {
                'auth': base64.b64encode((USER + ':' + PASSWORD).encode()).decode()}}})
            self.assertEqual(argv, probe.command('/synthetic/podman', self.private))
            self.assertEqual(env, probe.child_env(self.private))
            self.assertNotIn('REGISTRY_PASSWORD', os.environ)
            return 0, manifest(), b'', None
        with patch.object(probe.shutil, 'which', return_value='/synthetic/podman'), \
             patch.object(probe, 'bounded', side_effect=execute):
            result = probe.probe(self.identity, self.values, self.forbidden)
        self.assertEqual(result['access'], 'PASS')
        self.assertEqual(result['authfile_cleanup'], 'PASS')
        self.assertEqual(result['temporary_store_cleanup'], 'PASS')
        self.assertFalse(self.private.exists())
        self.assertEqual(os.environ['RUNNER_TEMP'], str(self.root))
        self.assertNotIn('REGISTRY_AUTH_FILE', os.environ)

    def test_cleanup_on_login_or_process_failure_and_existing_environment_restored(self):
        for where in ('login', 'process'):
            with self.subTest(where=where), patch.dict(os.environ, {'REGISTRY_PASSWORD': 'previous'}), \
                 patch.object(probe.shutil, 'which', return_value='/synthetic/podman'):
                target = probe.guard if where == 'login' else probe
                attribute = 'login' if where == 'login' else 'bounded'
                with patch.object(target, attribute, side_effect=RuntimeError('synthetic private error')):
                    with self.assertRaises(RuntimeError):
                        probe.probe(self.identity, self.values, self.forbidden)
                self.assertFalse(self.private.exists())
                self.assertEqual(os.environ['REGISTRY_PASSWORD'], 'previous')
                self.assertEqual(os.environ['RUNNER_TEMP'], str(self.root))

    def test_missing_engine_no_auth_and_safe_process_start_failure(self):
        with patch.object(probe.shutil, 'which', return_value=None):
            with self.assertRaises(ValueError):
                probe.probe(self.identity, self.values, self.forbidden)
        self.assertFalse(self.private.exists())
        for error, category in ((FileNotFoundError(PASSWORD), 'command-unavailable'),
                                (OSError(PASSWORD), 'command-start-failed')):
            with self.subTest(category=category), patch.object(probe.shutil, 'which', return_value='/synthetic/podman'), \
                 patch.object(probe, 'bounded', side_effect=error):
                result = probe.probe(self.identity, self.values, self.forbidden)
                self.assertEqual(result['category'], category)
                self.assertFalse(self.private.exists())

    def test_all_four_manifest_formats_and_malformed_descriptors(self):
        for media in probe.MEDIA_TYPES:
            with self.subTest(media=media):
                self.assertEqual(probe.manifest_valid(manifest(media)), media)
        invalid = [b'not-json', b'[]', b'{"schemaVersion":2,"schemaVersion":2}']
        for change in ({'schemaVersion': True}, {'schemaVersion': 1}, {'mediaType': 'unrecognized'},
                       {'manifests': []}, {'manifests': [{'digest': 'invalid', 'size': 1}]},
                       {'manifests': [{'digest': 'sha256:' + 'a' * 64, 'size': True}]},
                       {'manifests': [{'digest': 'sha256:' + 'a' * 64, 'size': -1}]},
                       {'manifests': [None] * 1001}):
            invalid.append(json.dumps(dict(json.loads(manifest()), **change)).encode())
        for data in invalid:
            with self.subTest(length=len(data)):
                self.assertEqual(probe.classify((0, data, b'', None), self.forbidden)['category'], 'invalid-manifest')

    def test_classification_is_fixed_and_never_reports_raw_diagnostic(self):
        for raw, category in ((b'unauthorized: private diagnostic', 'authentication-rejected'),
                              (b'x509: private diagnostic', 'tls-failure'),
                              (b'no such host: private diagnostic', 'network-failure'),
                              (b'manifest unknown: private diagnostic', 'image-reference-unavailable'),
                              (b'something unrecognized', 'command-failed')):
            with self.subTest(category=category):
                result = probe.classify((125, b'', raw, None), self.forbidden)
                self.assertEqual(result, dict(access='UNCONFIRMED', category=category, manifest_format=None))
                self.assertNotIn('private diagnostic', str(result))
        for reason in ('command-timeout', 'output-too-large'):
            self.assertEqual(probe.classify((-9, b'', b'', reason), self.forbidden)['category'], reason)

    def test_credentials_take_precedence_in_both_streams_and_over_timeout(self):
        self.assertIn(base64.b64encode((USER + ':' + PASSWORD).encode()), self.forbidden)
        for pattern in self.forbidden:
            for stream in ('stdout', 'stderr'):
                with self.subTest(encoding_length=len(pattern), stream=stream):
                    stdout, stderr = (pattern, b'unauthorized') if stream == 'stdout' else (b'', b'unauthorized ' + pattern)
                    result = probe.classify((-9, stdout, stderr, 'command-timeout'), self.forbidden)
                    self.assertEqual(result, dict(access='UNCONFIRMED', category='credential-detected', manifest_format=None))

    def test_actual_child_capture_timeout_and_each_stream_limit(self):
        argv = [sys.executable, '-c', "import os;os.write(1,b'out');os.write(2,b'err')"]
        self.assertEqual(probe.bounded(argv, {}), (0, b'out', b'err', None))
        started = time.monotonic()
        result = probe.bounded([sys.executable, '-c', 'import time;time.sleep(30)'], {}, timeout=.15)
        self.assertEqual(result[3], 'command-timeout')
        self.assertLess(time.monotonic() - started, 3)
        for fd in (1, 2):
            with self.subTest(fd=fd):
                result = probe.bounded([sys.executable, '-c', f'import os;os.write({fd},b"x"*20000)'], {}, limit=1024)
                self.assertEqual(result[3], 'output-too-large')
                self.assertLessEqual(len(result[fd]), 1024)

    def test_child_holding_pipe_after_leader_exit_is_terminated(self):
        pid_file = self.root / 'child.pid'
        code = ("import os,time\npid=os.fork()\nif pid:\n"
                f"    open({str(pid_file)!r},'w').write(str(pid))\n"
                "    os._exit(0)\nelse:\n    time.sleep(30)\n")
        result = probe.bounded([sys.executable, '-c', code], {}, timeout=.2)
        self.assertEqual(result[3], 'command-timeout')
        # The child has inherited the leader's dedicated process group.
        child_pid = int(pid_file.read_text())
        proc_stat = Path('/proc') / str(child_pid) / 'stat'
        deadline = time.monotonic() + 1
        while proc_stat.exists() and proc_stat.read_text().split()[2] != 'Z' and time.monotonic() < deadline:
            time.sleep(.01)
        if proc_stat.exists():
            self.assertEqual(proc_stat.read_text().split()[2], 'Z')

    def success(self):
        return dict(access='PASS', category='none', manifest_format='application/vnd.oci.image.index.v1+json',
                    authfile_cleanup='PASS', temporary_store_cleanup='PASS')

    def test_summary_binding_cleanup_and_checksum_verified(self):
        record = probe.write_summary(self.identity, self.success(), self.forbidden)
        probe.verify_summary(self.identity, self.forbidden)
        self.assertEqual(record['source_commit'], self.commit)
        self.assertEqual(record['credential_sources'], list(probe.INPUTS))
        self.assertEqual({p.name for p in self.public.iterdir()}, {'SUMMARY.json', 'SHA256SUMS'})
        self.assertTrue(all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in self.public.iterdir()))
        with self.assertRaises(FileExistsError):
            probe.write_summary(self.identity, self.success(), self.forbidden)
        (self.public / 'SHA256SUMS').write_text('wrong')
        with self.assertRaises(ValueError):
            probe.verify_summary(self.identity, self.forbidden)

    def test_summary_rejects_extra_keys_wrong_identity_and_inconsistent_outcome(self):
        record = probe.write_summary(self.identity, self.success(), self.forbidden)
        for change in ({'extra': 'unexpected'}, {'source_commit': 'f' * 40}, {'environment': 'test'},
                       {'status': 'BLOCKED'}, {'category': 'arbitrary text'}, {'schema_version': True},
                       {'manifest_format': 'unknown'}, {'authfile_cleanup': 'FAILED'}):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    probe.validate_summary(dict(record, **change), self.identity)

    def test_summary_rejects_symlinks_extra_members_and_private_residue(self):
        probe.write_summary(self.identity, self.success(), self.forbidden)
        extra = self.public / 'unexpected'
        extra.touch()
        with self.assertRaises(ValueError):
            probe.verify_summary(self.identity, self.forbidden)
        extra.unlink()
        self.private.mkdir(mode=0o700)
        with self.assertRaises(ValueError):
            probe.verify_summary(self.identity, self.forbidden)
        self.private.rmdir()
        target = self.public / 'SUMMARY.json'
        saved = self.root / 'saved.json'
        target.rename(saved)
        target.symlink_to(saved)
        with self.assertRaises(ValueError):
            probe.verify_summary(self.identity, self.forbidden)

    def test_summary_collision_denies_all_public_output(self):
        for collision in (b'PASS', b'SUMMARY.json', b'SHA256SUMS'):
            with self.subTest(collision=collision):
                with self.assertRaises(probe.guard.GuardError):
                    probe.write_summary(self.identity, self.success(), (collision,))
                self.assertFalse(self.public.exists())

    def test_cleanup_is_idempotent_and_preserves_other_paths(self):
        other = self.root / 'unrelated'
        other.mkdir()
        (other / 'keep').write_text('keep')
        self.private.symlink_to(other, target_is_directory=True)
        with self.assertRaises(ValueError):
            probe.cleanup(self.identity)
        self.assertEqual((other / 'keep').read_text(), 'keep')
        self.private.unlink()
        self.private.mkdir(mode=0o700)
        (self.private / 'link').symlink_to(other, target_is_directory=True)
        probe.cleanup(self.identity)
        probe.cleanup(self.identity)
        self.assertEqual((other / 'keep').read_text(), 'keep')

    def test_validate_and_cleanup_modes_do_not_require_credentials_or_podman(self):
        for name in self.values:
            del os.environ[name]
        with patch.object(probe.shutil, 'which', side_effect=AssertionError('no podman')):
            self.assertEqual(probe.main(['--validate-only']), 0)
            self.assertEqual(probe.main(['--cleanup']), 0)

    def test_cli_failure_suppresses_exception_and_credential_colliding_message(self):
        for value, expected in ((PASSWORD, 'Red Hat base diagnostic incomplete'), ('raw details', '')):
            with patch.dict(os.environ, {'CI_SECRET_REDHAT_PASSWORD': value}), \
                 patch.object(probe, 'selection', side_effect=RuntimeError(value)), \
                 contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(probe.main(['--run']), 1)
                self.assertNotIn(value, stderr.getvalue())
                if expected:
                    self.assertIn(expected, stderr.getvalue())
                else:
                    self.assertEqual(stderr.getvalue(), '')

    def test_end_to_end_cli_with_fake_podman_success_and_auth_rejection(self):
        # Real CLI, source check, bounded child, auth helper and summary guard.
        # Only the manifest executable is synthetic; no registry contact occurs.
        fake_bin = self.root / 'bin'
        fake_bin.mkdir()
        executable = fake_bin / 'podman'
        for number, code in enumerate((0, 125), start=1):
            with self.subTest(code=code):
                executable.write_text('#!' + sys.executable + '\nimport os,sys,json\n'
                                      'assert not any(k.startswith("CI_SECRET_") for k in os.environ)\n'
                                      'assert "REGISTRY_PASSWORD" not in os.environ\n'
                                      'assert sys.argv[-1] == ' + repr(probe.IMAGE) + '\n'
                                      + ('sys.stdout.write(' + repr(manifest().decode()) + ')\n' if code == 0
                                         else 'sys.stderr.write("unauthorized: synthetic detail")\n')
                                      + f'sys.exit({code})\n')
                executable.chmod(0o700)
                env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ['PATH'],
                           GITHUB_RUN_ATTEMPT=str(number))
                result = subprocess.run([sys.executable, '-B', str(Path(probe.__file__)), '--run'],
                                        env=env, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0 if code == 0 else 1, result.stderr)
                self.assertEqual(result.stdout + result.stderr, b'')
                verified = subprocess.run([sys.executable, '-B', str(Path(probe.__file__)), '--verify-summary'],
                                          env=env, capture_output=True, timeout=10)
                self.assertEqual(verified.returncode, 0, verified.stderr)
                public = self.root / f'ee-redhat-base-public-123-{number}'
                record = json.loads((public / 'SUMMARY.json').read_text())
                self.assertEqual(record['status'], 'PASS' if code == 0 else 'BLOCKED')
                self.assertEqual(record['category'], 'none' if code == 0 else 'authentication-rejected')
                self.assertNotIn('synthetic detail', str(record))
                self.assertFalse((self.root / f'ee-redhat-base-private-123-{number}').exists())


if __name__ == '__main__':
    unittest.main()
