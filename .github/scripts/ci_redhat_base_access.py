#!/usr/bin/env python3
"""Manual deploy-credential manifest check; only guarded metadata can be retained."""
import argparse
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import time

import ci_secrets as guard

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = 'heatmiser/ee-builds'
WORKFLOW = '.github/workflows/check-redhat-base-access.yml'
IMAGE = 'registry.redhat.io/ansible-automation-platform-26/ee-minimal-rhel9:latest'
INPUTS = ('REDHAT_USERNAME', 'REDHAT_PASSWORD')
TIME_LIMIT = 120
OUTPUT_LIMIT = 4 * 1024**2
MEDIA_TYPES = frozenset({
    'application/vnd.oci.image.index.v1+json',
    'application/vnd.docker.distribution.manifest.list.v2+json',
    'application/vnd.oci.image.manifest.v1+json',
    'application/vnd.docker.distribution.manifest.v2+json',
})
CATEGORIES = guard.ERROR_CATEGORIES | {'none', 'invalid-manifest'}


def need(condition):
    if not condition:
        raise ValueError('Diagnostic requirement failed')


def decode(content):
    def pairs(items):
        record = {}
        for key, value in items:
            need(key not in record)
            record[key] = value
        return record
    return json.loads(content, object_pairs_hook=pairs)


def bounded(argv, env, *, cwd=None, timeout=TIME_LIMIT, limit=OUTPUT_LIMIT):
    """Drain both pipes within a deadline; tear down the dedicated process group."""
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    streams = {proc.stdout: bytearray(), proc.stderr: bytearray()}
    active = set(streams)
    deadline = time.monotonic() + timeout
    reason = None
    try:
        while active:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                reason = 'command-timeout'
                break
            ready, _, _ = select.select(list(active), [], [], min(remaining, .2))
            for stream in ready:
                chunk = os.read(stream.fileno(), 65536)
                if not chunk:
                    active.remove(stream)
                    continue
                available = limit - len(streams[stream])
                streams[stream].extend(chunk[:available])
                if len(chunk) > available:
                    reason = 'output-too-large'
                    break
            if reason:
                break
        if reason is None:
            try:
                proc.wait(timeout=max(.001, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                reason = 'command-timeout'
    finally:
        # Children can keep the pipes open after the leader exits.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        proc.stdout.close()
        proc.stderr.close()
    return proc.returncode, bytes(streams[proc.stdout]), bytes(streams[proc.stderr]), reason


def selection():
    env = os.environ
    need(env.get('GITHUB_ACTIONS') == 'true' and env.get('RUNNER_OS') == 'Linux'
         and env.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
         and env.get('GITHUB_REPOSITORY') == REPOSITORY
         and env.get('GITHUB_REF') == 'refs/heads/main'
         and env.get('GITHUB_WORKFLOW_REF') == REPOSITORY + '/' + WORKFLOW + '@refs/heads/main')
    commit = env.get('GITHUB_SHA', '')
    run, attempt = env.get('GITHUB_RUN_ID', ''), env.get('GITHUB_RUN_ATTEMPT', '')
    need(re.fullmatch(r'[a-f0-9]{40}', commit) and env.get('GITHUB_WORKFLOW_SHA') == commit
         and re.fullmatch(r'[1-9][0-9]{0,19}', run)
         and re.fullmatch(r'[1-9][0-9]{0,5}', attempt))
    with Path(env['GITHUB_EVENT_PATH']).open('rb') as stream:
        event = decode(stream.read(128 * 1024 + 1))
        need(stream.tell() <= 128 * 1024)
    need(isinstance(event, dict) and event.get('repository', {}).get('full_name') == REPOSITORY
         and event.get('ref') in {'main', 'refs/heads/main'}
         and event.get('inputs') == {'confirm_access': 'true'})
    return dict(source_commit=commit, run_id=run, run_attempt=attempt)


def credentials():
    values = {}
    for name in INPUTS:
        item = os.environ.get('CI_SECRET_' + name, '')
        need(item and len(item.encode('utf-8')) <= 65536 and not any(c in item for c in '\r\n\0'))
        values['CI_SECRET_' + name] = item
    return values


def check_source(forbidden=()):
    env = {k: os.environ[k] for k in ('PATH', 'LANG', 'LC_ALL') if k in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null')
    code, stdout, stderr, reason = bounded(['git', 'rev-parse', 'HEAD'], env, cwd=ROOT,
                                          timeout=10, limit=4096)
    for content in (stdout, stderr):
        guard.inspect_stream(io.BytesIO(content), forbidden)
    need(reason is None and code == 0 and stdout == (os.environ['GITHUB_SHA'] + '\n').encode())


def paths(identity):
    root = Path(os.environ['RUNNER_TEMP'])
    need(root.is_absolute() and not any(p.is_symlink() for p in (root, *root.parents)))
    info = root.stat()
    need(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid())
    suffix = identity['run_id'] + '-' + identity['run_attempt']
    return root / ('ee-redhat-base-private-' + suffix), root / ('ee-redhat-base-public-' + suffix)


def owned_directory(path):
    need(not path.is_symlink())
    info = path.stat()
    need(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
         and stat.S_IMODE(info.st_mode) == 0o700)


def cleanup(identity):
    private, _ = paths(identity)
    if private.exists() or private.is_symlink():
        owned_directory(private)
        shutil.rmtree(private)
    need(not private.exists() and not private.is_symlink())


@contextmanager
def auth_environment(private, values):
    """Use the production authfile writer, without changing shared helper behavior."""
    changes = dict(RUNNER_TEMP=str(private), REGISTRY_AUTH_FILE=str(private / 'ee-auth-redhat-base.json'),
                   REGISTRY_USERNAME=values['CI_SECRET_REDHAT_USERNAME'],
                   REGISTRY_PASSWORD=values['CI_SECRET_REDHAT_PASSWORD'])
    previous = {name: os.environ.get(name) for name in changes}
    os.environ.update(changes)
    try:
        yield
    finally:
        for name, item in previous.items():
            if item is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = item


def child_env(private):
    env = {k: os.environ[k] for k in ('PATH', 'LANG', 'LC_ALL') if k in os.environ}
    env.update(HOME=str(private / 'home'), XDG_CONFIG_HOME=str(private / 'config'),
               XDG_DATA_HOME=str(private / 'data'), XDG_CACHE_HOME=str(private / 'cache'),
               XDG_RUNTIME_DIR=str(private / 'runtime'),
               REGISTRY_AUTH_FILE=str(private / 'ee-auth-redhat-base.json'))
    return env


def command(executable, private):
    return [executable, '--remote=false', '--root', str(private / 'graph'),
            '--runroot', str(private / 'run'), '--storage-driver', 'vfs', '--events-backend', 'none',
            'manifest', 'inspect', '--authfile', str(private / 'ee-auth-redhat-base.json'),
            '--tls-verify=true', IMAGE]


def manifest_valid(content):
    record = decode(content)
    need(isinstance(record, dict) and type(record.get('schemaVersion')) is int
         and record['schemaVersion'] == 2 and record.get('mediaType') in MEDIA_TYPES)

    def descriptor(item):
        need(isinstance(item, dict) and isinstance(item.get('digest'), str)
             and re.fullmatch(r'sha256:[a-f0-9]{64}', item['digest'])
             and type(item.get('size')) is int and item['size'] >= 0)

    if record['mediaType'] in {'application/vnd.oci.image.index.v1+json',
                               'application/vnd.docker.distribution.manifest.list.v2+json'}:
        need(isinstance(record.get('manifests'), list) and 1 <= len(record['manifests']) <= 1000)
        for item in record['manifests']:
            descriptor(item)
    else:
        descriptor(record.get('config'))
        need(isinstance(record.get('layers'), list) and len(record['layers']) <= 1000)
        for item in record['layers']:
            descriptor(item)
    return record['mediaType']


def classify(result, forbidden):
    code, stdout, stderr, reason = result
    try:
        for content in (stdout, stderr):
            guard.inspect_stream(io.BytesIO(content), forbidden)
    except guard.GuardError:
        return dict(access='UNCONFIRMED', category='credential-detected', manifest_format=None)
    if reason:
        need(reason in {'command-timeout', 'output-too-large'})
        return dict(access='UNCONFIRMED', category=reason, manifest_format=None)
    if code:
        category = guard.command_category((io.BytesIO(stdout), io.BytesIO(stderr)))
        return dict(access='UNCONFIRMED', category=guard.safe_category(category), manifest_format=None)
    try:
        kind = manifest_valid(stdout)
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        return dict(access='UNCONFIRMED', category='invalid-manifest', manifest_format=None)
    return dict(access='PASS', category='none', manifest_format=kind)


def probe(identity, values, forbidden):
    executable = shutil.which('podman')
    need(executable is not None)
    private, public = paths(identity)
    need(not public.exists() and not public.is_symlink())
    private.mkdir(mode=0o700)
    try:
        for name in ('home', 'config', 'data', 'cache', 'runtime', 'graph', 'run'):
            (private / name).mkdir(mode=0o700)
        with auth_environment(private, values):
            guard.login('registry.redhat.io')
        try:
            outcome = classify(bounded(command(executable, private), child_env(private)), forbidden)
        except FileNotFoundError:
            outcome = dict(access='UNCONFIRMED', category='command-unavailable', manifest_format=None)
        except (OSError, subprocess.SubprocessError):
            outcome = dict(access='UNCONFIRMED', category='command-start-failed', manifest_format=None)
    finally:
        cleanup(identity)
    return dict(outcome, authfile_cleanup='PASS', temporary_store_cleanup='PASS')


def validate_summary(record, identity):
    fixed = dict(schema_version=1, repository=REPOSITORY, workflow=WORKFLOW, environment='deploy',
                 image=IMAGE, scope='CURRENT_CI_MANIFEST_ACCESS_ONLY', credential_sources=list(INPUTS),
                 tls_verification='REQUIRED', image_layers='NOT_DOWNLOADED', publication='NOT_RUN',
                 raw_output='NOT_RETAINED_OR_SHARED', authfile_cleanup='PASS', temporary_store_cleanup='PASS',
                 **identity)
    need(isinstance(record, dict) and set(record) == set(fixed) | {'status', 'access', 'category', 'manifest_format'}
         and type(record.get('schema_version')) is int
         and all(record.get(k) == v for k, v in fixed.items())
         and record.get('category') in CATEGORIES)
    if record.get('status') == 'PASS':
        need(record['access'] == 'PASS' and record['category'] == 'none' and record['manifest_format'] in MEDIA_TYPES)
    else:
        need(record.get('status') == 'BLOCKED' and record['access'] == 'UNCONFIRMED'
             and record['category'] != 'none' and record['manifest_format'] is None)


def write_summary(identity, outcome, forbidden):
    record = dict(schema_version=1, repository=REPOSITORY, workflow=WORKFLOW, environment='deploy',
                  image=IMAGE, scope='CURRENT_CI_MANIFEST_ACCESS_ONLY', credential_sources=list(INPUTS),
                  tls_verification='REQUIRED', image_layers='NOT_DOWNLOADED', publication='NOT_RUN',
                  raw_output='NOT_RETAINED_OR_SHARED', status='PASS' if outcome['access'] == 'PASS' else 'BLOCKED',
                  **identity, **outcome)
    validate_summary(record, identity)
    content = (json.dumps(record, sort_keys=True, indent=2) + '\n').encode()
    checksum = (hashlib.sha256(content).hexdigest() + '  SUMMARY.json\n').encode()
    # Inspect both files and their fixed names before creating any uploadable bytes.
    for data in (b'SUMMARY.json', b'SHA256SUMS', content, checksum):
        guard.inspect_stream(io.BytesIO(data), forbidden)
    private, public = paths(identity)
    need(not private.exists() and not private.is_symlink())
    public.mkdir(mode=0o700)
    for name, data in (('SUMMARY.json', content), ('SHA256SUMS', checksum)):
        with (public / name).open('xb') as stream:
            os.chmod(public / name, 0o600)
            stream.write(data)
    return record


def verify_summary(identity, forbidden):
    private, public = paths(identity)
    need(not private.exists() and not private.is_symlink())
    owned_directory(public)
    need({p.name for p in public.iterdir()} == {'SUMMARY.json', 'SHA256SUMS'})
    data = {}
    for name in ('SUMMARY.json', 'SHA256SUMS'):
        path = public / name
        info = path.lstat()
        need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
             and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= 16384)
        data[name] = path.read_bytes()
        guard.inspect_stream(io.BytesIO(name.encode()), forbidden)
        guard.inspect_stream(io.BytesIO(data[name]), forbidden)
    validate_summary(decode(data['SUMMARY.json']), identity)
    need(data['SHA256SUMS'] == (hashlib.sha256(data['SUMMARY.json']).hexdigest() + '  SUMMARY.json\n').encode())


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for name in ('validate-only', 'run', 'cleanup', 'verify-summary'):
        modes.add_argument('--' + name, action='store_true')
    args = parser.parse_args(argv)
    forbidden = ()
    try:
        identity = selection()
        if args.cleanup:
            cleanup(identity)
            return 0
        if args.validate_only:
            check_source()
            return 0
        values = credentials()
        forbidden = guard.patterns(values)
        need(bool(forbidden))
        check_source(forbidden)
        if args.verify_summary:
            verify_summary(identity, forbidden)
            return 0
        record = write_summary(identity, probe(identity, values, forbidden), forbidden)
        return 0 if record['status'] == 'PASS' else 1
    except Exception:
        # Never format exception attributes, tool output, paths or input values.
        message = b'Red Hat base diagnostic incomplete; raw details suppressed.\n'
        try:
            # Include available inputs even if selection or credential validation failed.
            guard.inspect_stream(io.BytesIO(message), guard.patterns())
            sys.stderr.write(message.decode())
        except Exception:
            pass
        return 1


if __name__ == '__main__':
    sys.exit(main())
