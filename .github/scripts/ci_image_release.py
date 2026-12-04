#!/usr/bin/env python3
"""Explicit Antigravity Quay release with independent registry verification.

Post-push failures may leave tags live. Raw diagnostics and publication evidence
remain runner-private; only checked success metadata is uploadable.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys

import ci_publication as ci
import ci_secrets
from ci_registry_canary import store

REPOSITORY = "heatmiser/ee-builds"
PROJECT = "antigravity-ai-helpers"
DESTINATION = "quay.io/s4v0/" + PROJECT


def selection(*, optional=False):
    event = ci.read_json(Path(os.environ.get("GITHUB_EVENT_PATH", "/nonexistent")))
    inputs = event.get("inputs", {})
    requested = inputs.get("publish_image", "false")
    ci.require(requested in ("true", "false"), "Invalid publication input")
    if optional and requested == "false":
        return None
    ci.require(requested == "true" and inputs.get("image_name") == PROJECT
               and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
               and os.environ.get("GITHUB_REF") == "refs/heads/main"
               and os.environ.get("GITHUB_REPOSITORY") == REPOSITORY
               and event.get("repository", {}).get("full_name") == REPOSITORY,
               "Require explicit manual main Antigravity release selection")
    data = ci.context("production")
    data.update(run_id=os.environ["GITHUB_RUN_ID"], run_attempt=os.environ["GITHUB_RUN_ATTEMPT"])
    return data


def validate(build_output):
    data = selection()
    names = ("QUAY_USERNAME", "QUAY_PASSWORD", "GITHUB_TOKEN")
    ci.require(all(os.environ.get("CI_SECRET_" + name) for name in names)
               and os.environ["CI_SECRET_QUAY_USERNAME"] == "s4v0"
               and os.environ.get("REGISTRY_USERNAME") == os.environ["CI_SECRET_QUAY_USERNAME"]
               and os.environ.get("REGISTRY_PASSWORD") == os.environ["CI_SECRET_QUAY_PASSWORD"],
               "Release credentials missing or inconsistent")
    # This path is the current matrix job's build output, never an artifact download.
    expected = Path(os.environ["RUNNER_TEMP"]).resolve() / ("plain-image-" + PROJECT)
    ci.require(build_output == expected and build_output.resolve() == build_output,
               "Require current job inspected build output")
    record = ci.read_json(build_output / "public/receipt.json")
    ci.require(record.get("project") == PROJECT and record.get("source_commit") == data["commit"]
               and record.get("channel") == "production" and record.get("tag") == "latest"
               and record.get("runtime_checks") == record.get("credential_check") == "PASS"
               and type(record.get("image_layers")) is int and record["image_layers"] > 0,
               "Release build receipt differs from selection")
    ci.normalize_image_id(record.get("image_id"))
    # The publisher subsequently validates every inspection tree binding and the
    # full receipt schema before any login or registry write.
    return data, record


def login(private):
    ci.captured("login", ["podman", "login", "--authfile", str(private / "auth.json"),
                          "--username", "s4v0", "--password-stdin", "quay.io"], private,
                input=(os.environ["CI_SECRET_QUAY_PASSWORD"] + "\n").encode(), timeout=120)


def runtime(identity, private):
    for stage, command in (
        ("agy", ["--entrypoint", "agy", identity, "--version"]),
        ("tools", ["--entrypoint", "sh", identity, "-c", ci.ci_report.TOOL_CHECK]),
    ):
        ci.captured("runtime-" + stage,
                    ["podman", "run", "--rm", "--pull=never", "--network=none",
                     "-e", "AGY_HEADLESS=1", "-e", "AGY_TRUST_WORKSPACE=true", *command],
                    private, timeout=120)


def scan_diagnostics(private, publication):
    forbidden = ci.variants()
    # Do not traverse graph/run storage, which contains unrelated engine data.
    for directory in (private, private / "resolve-store", private / "pull-store", publication):
        for pattern in ("*.stdout", "*.stderr"):
            for path in directory.glob(pattern):
                ci.require(path.is_file() and not path.is_symlink(), "Unsafe release diagnostics")
                with path.open("rb") as stream:
                    ci.inspect_known(stream, forbidden)


def run(build_output, output):
    data, record = validate(build_output)
    private = ci.new_private(output)
    publication = build_output / "private/publication"
    try:
        # Retain fixed identity and intent even if a push fails before returning.
        tags = [DESTINATION + ":latest", DESTINATION + ":" + data["commit"]]
        (private / "intent.json").write_text(json.dumps({
            "source_commit": data["commit"], "run_id": data["run_id"],
            "run_attempt": data["run_attempt"], "tags": tags,
            "failure_may_leave_tags_live": True}) + "\n")
        published = ci.publish(PROJECT, "production", build_output)
        ci.require(published.get("tags") == tags
                   and isinstance(published.get("digest"), str)
                   and re.fullmatch(r"sha256:[a-f0-9]{64}", published["digest"]),
                   "Unexpected release publication evidence")
        reference = DESTINATION + "@" + published["digest"]
        identity = record["image_id"]
        with store(private, "resolve-store") as resolve:
            try:
                login(resolve)
                for index, tag in enumerate(tags):
                    ci.captured("resolve-tag-" + str(index),
                                ["podman", "pull", "--authfile", str(resolve / "auth.json"), tag], resolve)
                    digests = ci.read_json(ci.captured("tag-digests-" + str(index),
                        ["podman", "image", "inspect", "--format", "{{json .RepoDigests}}", tag], resolve))
                    ci.require(isinstance(digests, list) and digests
                               and all(isinstance(d, str) for d in digests) and set(digests) == {reference},
                               "Remote tag digest differs from push evidence")
            finally:
                (resolve / "auth.json").unlink(missing_ok=True)
        with store(private, "pull-store") as pulled:
            try:
                login(pulled)
                ci.captured("pull-digest", ["podman", "pull", "--authfile", str(pulled / "auth.json"),
                                            reference], pulled)
                observed = ci.captured("image-id", ["podman", "image", "inspect", "--format", "{{.Id}}",
                                                     reference], pulled).read_text().strip()
                ci.require(ci.normalize_image_id(observed) == identity, "Pulled image differs from built image")
                runtime(identity, pulled)
                oci = pulled / "oci"
                ci.captured("export", ["podman", "save", "--format", "oci-dir", "--uncompressed",
                                       "--output", str(oci), identity], pulled)
                layers = ci.inspect_oci(oci, ci.Payloads(pulled / "payloads", ci.variants()), identity)
                ci.require(layers == record["image_layers"], "Pulled layer count differs from build")
            finally:
                (pulled / "auth.json").unlink(missing_ok=True)
        scan_diagnostics(private, publication)
        summary = dict(schema_version=1, status="PASS", environment="deploy", project=PROJECT,
                       source_commit=data["commit"], run_id=data["run_id"], run_attempt=data["run_attempt"],
                       tags=tags, reference=reference, image_id=identity, image_layers=layers,
                       inspected_image_publication="PASS", remote_tags_digest="PASS", isolated_digest_pull="PASS",
                       runtime_tools="PASS", configuration_history_all_layers="PASS",
                       supplied_quay_values_and_job_token="PASS", authfile_cleanup="PASS",
                       upstream_generic_scan="NOT_RUN", signing_sbom_attestations="NOT_RUN")
        content = json.dumps(summary, sort_keys=True, indent=2) + "\n"
        ci_secrets.inspect_bytes(content)
        candidate = private / "candidate"
        candidate.mkdir(mode=0o700)
        (candidate / "SUMMARY.json").write_text(content)
        checksum = ci.digest(candidate / "SUMMARY.json") + "  SUMMARY.json\n"
        ci_secrets.inspect_bytes(checksum)
        (candidate / "SHA256SUMS").write_text(checksum)
        candidate.rename(output / "public")
    finally:
        for directory in (private, private / "resolve-store", private / "pull-store", publication):
            (directory / "auth.json").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-request", action="store_true")
    parser.add_argument("--build-output", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.check_request:
            ci.require(args.build_output is None and args.output is None, "Invalid request-check arguments")
            selection(optional=True)
            print("Image publication request checked")
        else:
            ci.require(args.build_output is not None and args.output is not None, "Release paths required")
            run(args.build_output, args.output)
            print("Antigravity release verified; checked digest summary retained")
    except Exception:
        print("Antigravity release incomplete; publication may have occurred; raw details suppressed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
