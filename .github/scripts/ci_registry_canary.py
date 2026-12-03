#!/usr/bin/env python3
"""Explicit manual Codex GHCR publication and isolated digest-pull qualification.

Raw diagnostics and OCI exports stay in runner-private temporary storage. Only
the checked summary and checksum may be uploaded. No shared tag or deletion.
The job token and invented canaries are matched with supported encodings; other
workflow credentials are not supplied. A failed run may already have pushed its
unique tag. Runner-private diagnostics are ephemeral, not durable artifacts.
"""

import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import uuid

import ci_publication as ci
import ci_secrets


PROJECT = "codex-ai-helpers"
REPOSITORY = "heatmiser/ee-builds"


def validate():
    data = ci.context("devel")
    event = ci.read_json(Path(os.environ["GITHUB_EVENT_PATH"]))
    ci.require(data["event"] == "workflow_dispatch" and data["repository"] == REPOSITORY
               and event.get("inputs", {}).get("registry_canary") == "true"
               and event.get("inputs", {}).get("image_name") == PROJECT,
               "Canary requires explicit manual Codex selection")
    ci.require(re.fullmatch(r"manual-[1-9][0-9]*-[1-9][0-9]*-[a-f0-9]{7}", data["tag"]),
               "Invalid canary tag")
    token = os.environ.get("CI_SECRET_GITHUB_TOKEN", "")
    ci.require(bool(token) and os.environ.get("REGISTRY_PASSWORD") == token
               and bool(os.environ.get("REGISTRY_USERNAME")), "Canary job credentials missing")
    return data


@contextlib.contextmanager
def canaries():
    """Keep real job-token matching and add invented non-registry inputs."""
    saved = dict(os.environ)
    try:
        for name in ci_secrets.SECRET_NAMES - {"GITHUB_TOKEN"}:
            os.environ["CI_SECRET_" + name] = "synthetic-ghcr-" + uuid.uuid4().hex + ":/+$42"
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


@contextlib.contextmanager
def store(private, name):
    """Force every production Podman subprocess into this store."""
    root = private / name
    root.mkdir(mode=0o700)
    for directory in ("graph", "run", "bin", "home"):
        (root / directory).mkdir(mode=0o700)
    engine = shutil.which("podman")
    ci.require(engine is not None, "Podman unavailable")
    command = [str(Path(engine).resolve()), "--root", str(root / "graph"),
               "--runroot", str(root / "run")]
    wrapper = root / "bin/podman"
    wrapper.write_text("#!/bin/sh\nexec " + " ".join(map(shlex.quote, command)) + ' "$@"\n')
    wrapper.chmod(0o700)
    previous = os.environ.get("PATH", "")
    os.environ["PATH"] = str(root / "bin") + os.pathsep + previous
    try:
        for field, expected in ((".Store.GraphRoot", root / "graph"), (".Store.RunRoot", root / "run")):
            observed = ci.captured("store-" + field.split(".")[-1].lower(),
                                   ["podman", "info", "--format", "{{" + field + "}}"], root)
            ci.require(observed.read_text().strip() == str(expected), "Unexpected Podman store")
        rootless = ci.captured("rootless", ["podman", "info", "--format", "{{.Host.Security.Rootless}}"], root)
        ci.require(rootless.read_text().strip() == "true", "Rootless Podman required")
        yield root
    finally:
        os.environ["PATH"] = previous


def runtime(identity, private):
    for name, command in (
        ("codex", ["--entrypoint", "codex", identity, "--version"]),
        ("tools", ["--entrypoint", "sh", identity, "-c", ci.ci_report.TOOL_CHECK]),
        ("ffmpeg", ["--entrypoint", "ffmpeg", identity, "-version"]),
        ("ffprobe", ["--entrypoint", "ffprobe", identity, "-version"]),
    ):
        ci.captured("runtime-" + name, ["podman", "run", "--rm", "--pull=never", "--network=none",
                                       *command], private, timeout=120)


def scan_files(private):
    """Scan diagnostics without recursively reading the engine's storage."""
    forbidden = ci.variants()
    for directory in (private, private / "build-store", private / "pull-store", private / "roundtrip",
                      private / "build/private/publication"):
        for pattern in ("*.stdout", "*.stderr"):
            for path in directory.glob(pattern):
                with path.open("rb") as stream:
                    ci.inspect_known(stream, forbidden)


def run(output):
    data = validate()
    private = ci.new_private(output)
    # Existing production tools also isolate child HOME/auth and strip credentials.
    try:
        with canaries():
            with store(private, "build-store"):
                built = ci.build(PROJECT, "devel", private / "build")
                runtime(built["image_id"], private)
                published = ci.publish(PROJECT, "devel", private / "build")
            expected = "ghcr.io/heatmiser/" + PROJECT + ":" + data["tag"]
            ci.require(published["tags"] == [expected]
                       and re.fullmatch(r"sha256:[a-f0-9]{64}", published["digest"]),
                       "Unexpected canary publication")
            reference = "ghcr.io/heatmiser/" + PROJECT + "@" + published["digest"]
            roundtrip = private / "roundtrip"
            roundtrip.mkdir(mode=0o700)
            (roundtrip / "home").mkdir(mode=0o700)
            try:
                with store(private, "pull-store"):
                    ci.captured("login", ["podman", "login", "--authfile", str(roundtrip / "auth.json"),
                                          "--username", os.environ["REGISTRY_USERNAME"],
                                          "--password-stdin", "ghcr.io"], roundtrip,
                                input=(os.environ["REGISTRY_PASSWORD"] + "\n").encode(), timeout=120)
                    ci.captured("pull", ["podman", "pull", "--authfile", str(roundtrip / "auth.json"),
                                         reference], roundtrip)
                    identity = ci.normalize_image_id(ci.captured(
                        "image-id", ["podman", "image", "inspect", "--format", "{{.Id}}", reference],
                        roundtrip).read_text().strip())
                    ci.require(identity == built["image_id"], "Pulled image differs from built image")
                    runtime(identity, roundtrip)
                    oci = roundtrip / "oci"
                    ci.captured("export", ["podman", "save", "--format", "oci-dir", "--uncompressed",
                                           "--output", str(oci), identity], roundtrip)
                    layers = ci.inspect_oci(oci, ci.Payloads(roundtrip / "payloads", ci.variants()), identity)
                    ci.require(layers == built["image_layers"], "Pulled layer count differs")
            finally:
                (roundtrip / "auth.json").unlink(missing_ok=True)
            scan_files(private)
            summary = dict(schema_version=1, status="PASS", project=PROJECT,
                           source_commit=data["commit"], tag=data["tag"], image_id=identity,
                           registry_digest=published["digest"], reference=reference, image_layers=layers,
                           build="PASS", publication="PASS", isolated_digest_pull="PASS",
                           runtime_media_checks="PASS", configuration_history_all_layers="PASS",
                           job_token_and_synthetic_value_check="PASS", authfile_cleanup="PASS",
                           upstream_scan="NOT_RUN", other_workflow_credentials="NOT_PROVIDED")
            content = json.dumps(summary, sort_keys=True, indent=2) + "\n"
            ci_secrets.inspect_bytes(content)
            public = output / "public"
            public.mkdir(mode=0o700)
            path = public / "SUMMARY.json"
            path.write_text(content)
            checksum = ci.digest(path) + "  SUMMARY.json\n"
            ci_secrets.inspect_bytes(checksum)
            (public / "SHA256SUMS").write_text(checksum)
    finally:
        (private / "auth.json").unlink(missing_ok=True)
        (private / "build/private/auth.json").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        run(args.output)
    except Exception:
        print("Canary incomplete; publication may have occurred; private diagnostics retained", file=sys.stderr)
        return 1
    print("Codex registry canary passed; checked summary retained")
    return 0


if __name__ == "__main__":
    sys.exit(main())
