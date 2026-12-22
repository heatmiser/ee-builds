#!/usr/bin/env python3
"""Explicit checked Quay release with independent registry verification.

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
PROJECTS = frozenset({"antigravity-ai-helpers", "antigravity-preso-helpers",
                      "codex-ai-helpers", "gemini-ai-helpers", "opencode-ai-helpers"})
DESTINATION = "quay.io/s4v0/" + PROJECT
PHASES = frozenset({"validation", "setup", "publication", "resolve-store", "tag-resolution",
                    "pull-store", "digest-pull", "identity", "runtime", "layers", "diagnostics", "summary"})
OPERATIONS = frozenset({"source", "release-head", "image-id", "login", "push-0", "push-1", "store-graphroot",
                        "store-runroot", "rootless", "resolve-tag-0", "resolve-tag-1", "tag-digests-0",
                        "tag-digests-1", "pull-digest", "runtime-agy", "runtime-tools", "runtime-preso",
                        "runtime-codex", "runtime-gemini", "runtime-opencode", "export"})
REASONS = {
    "Inspected image or public evidence changed; publication denied": "inspection-binding-changed",
    "Known credential found; publication denied": "credential-detected",
    "Registry digest is invalid or differs across tags": "push-digest-mismatch",
    "Checkout differs from inspected source": "source-mismatch",
    "Local image differs from inspected image": "local-image-mismatch",
    "Unexpected Podman store": "store-mismatch",
    "Rootless Podman required": "rootless-required",
    "Remote tag digest differs from push evidence": "remote-digest-mismatch",
    "Release source is no longer current main": "stale-source",
    "Pulled image differs from built image": "pulled-image-mismatch",
    "Pulled layer count differs from build": "layer-count-mismatch",
    "Metadata file is missing, unsafe or oversized": "metadata-unavailable",
}


def failure_metadata(error, phase):
    """No exception text, argv, paths or unchecked attributes cross this boundary."""
    operation, category, status, reason = "unknown", "operation-failed", None, "unknown"
    if type(error) is ci.CapturedFailure:
        candidate = getattr(error, "operation", None)
        if type(candidate) is str and candidate in OPERATIONS:
            operation = candidate
        candidate = getattr(error, "category", None)
        if type(candidate) is str and candidate in ci_secrets.ERROR_CATEGORIES:
            category = candidate
        status = ci_secrets.safe_exit_status(getattr(error, "exit_status", None))
    elif type(error) is ci.PublicError:
        category = "protection-denied"
        if len(error.args) == 1 and type(error.args[0]) is str:
            reason = REASONS.get(error.args[0], "unknown")
    return dict(phase=phase if type(phase) is str and phase in PHASES else "unknown",
                operation=operation, category=category, exit_status=status, reason=reason)


def selection(*, optional=False, project=None):
    event = ci.read_json(Path(os.environ.get("GITHUB_EVENT_PATH", "/nonexistent")))
    name = os.environ.get("GITHUB_EVENT_NAME")
    inputs = event.get("inputs", {})
    if project is not None:
        ci.require(project in PROJECTS, "Require allowlisted release project")
    if name == "workflow_dispatch":
        requested = inputs.get("publish_image", "false")
        ci.require(requested in ("true", "false"), "Invalid publication input")
        if optional and requested == "false":
            return None
        # Per-image workflows carry no image_name input; the fixed --project
        # argument supplies the manual release selection instead.
        selected = inputs.get("image_name") or project
        ci.require(requested == "true" and selected in PROJECTS and (project is None or selected == project),
                   "Require explicit manual release selection")
    else:
        ci.require(name == "push" and not inputs, "Require main push or explicit manual release")
    ci.require(os.environ.get("GITHUB_REF") == "refs/heads/main"
               and os.environ.get("GITHUB_REPOSITORY") == REPOSITORY
               and event.get("repository", {}).get("full_name") == REPOSITORY,
               "Require main in the release repository")
    data = ci.context("production")
    data.update(run_id=os.environ["GITHUB_RUN_ID"], run_attempt=os.environ["GITHUB_RUN_ATTEMPT"])
    return data


def validate(build_output, project=PROJECT):
    ci.require(project in PROJECTS, "Require allowlisted release project")
    data = selection(project=project)
    names = ("QUAY_USERNAME", "QUAY_PASSWORD", "GITHUB_TOKEN")
    ci.require(all(os.environ.get("CI_SECRET_" + name) for name in names)
               and os.environ["CI_SECRET_QUAY_USERNAME"] == "s4v0"
               and os.environ.get("REGISTRY_USERNAME") == os.environ["CI_SECRET_QUAY_USERNAME"]
               and os.environ.get("REGISTRY_PASSWORD") == os.environ["CI_SECRET_QUAY_PASSWORD"],
               "Release credentials missing or inconsistent")
    # This path is the current matrix job's build output, never an artifact download.
    expected = Path(os.environ["RUNNER_TEMP"]).resolve() / ("plain-image-" + project)
    ci.require(build_output == expected and build_output.resolve() == build_output,
               "Require current job inspected build output")
    record = ci.read_json(build_output / "public/receipt.json")
    ci.require(record.get("project") == project and record.get("source_commit") == data["commit"]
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


def runtime(identity, private, project=PROJECT):
    # Per-project CLI spot check, mirroring ci_report's image.yaml contract.
    config = ci.ROOT / project / "image.yaml"
    ci.require(config.is_file() and not config.is_symlink(), "Release runtime check requires image metadata")
    match = re.findall(r"(?m)^cli_binary:[ \t]*([A-Za-z][A-Za-z0-9_-]{0,63})[ \t]*$", config.read_text())
    ci.require(len(match) == 1, "Release runtime check requires a single cli_binary")
    checks = [
        (match[0], ["--entrypoint", match[0], identity, "--version"]),
        ("tools", ["--entrypoint", "sh", identity, "-c", ci.ci_report.TOOL_CHECK]),
    ]
    if project == "antigravity-preso-helpers":
        checks.append(("preso", ["--entrypoint", "/usr/local/bin/preso-smoke-check.sh", identity]))
    env = (["-e", "AGY_HEADLESS=1", "-e", "AGY_TRUST_WORKSPACE=true"]
           if project in ("antigravity-ai-helpers", "antigravity-preso-helpers") else [])
    for stage, command in checks:
        ci.captured("runtime-" + stage,
                    ["podman", "run", "--rm", "--pull=never", "--network=none", *env, *command],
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


def run(build_output, output, *, project=PROJECT, diagnostic=None):
    diagnostic = {} if diagnostic is None else diagnostic
    diagnostic["phase"] = "validation"
    data, record = validate(build_output, project=project)
    destination = "quay.io/s4v0/" + project
    diagnostic["phase"] = "setup"
    private = ci.new_private(output)
    publication = build_output / "private/publication"
    try:
        # Retain fixed identity and intent even if a push fails before returning.
        tags = [destination + ":latest", destination + ":" + data["commit"]]
        (private / "intent.json").write_text(json.dumps({
            "source_commit": data["commit"], "run_id": data["run_id"],
            "run_attempt": data["run_attempt"], "tags": tags,
            "failure_may_leave_tags_live": True}) + "\n")
        diagnostic["phase"] = "publication"
        # Concurrency serializes jobs, but reruns may arrive out of source order.
        # Refuse a superseded source before login or either registry write.
        current = ci.captured("release-head", ["git", "ls-remote",
            "https://github.com/heatmiser/ee-builds.git", "refs/heads/main"], private,
            timeout=120).read_text().strip()
        ci.require(current == data["commit"] + "\trefs/heads/main",
                   "Release source is no longer current main")
        published = ci.publish(project, "production", build_output)
        ci.require(published.get("tags") == tags
                   and isinstance(published.get("digest"), str)
                   and re.fullmatch(r"sha256:[a-f0-9]{64}", published["digest"]),
                   "Unexpected release publication evidence")
        reference = destination + "@" + published["digest"]
        identity = record["image_id"]
        diagnostic["phase"] = "resolve-store"
        with store(private, "resolve-store") as resolve:
            try:
                login(resolve)
                diagnostic["phase"] = "tag-resolution"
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
        diagnostic["phase"] = "pull-store"
        with store(private, "pull-store") as pulled:
            try:
                login(pulled)
                diagnostic["phase"] = "digest-pull"
                ci.captured("pull-digest", ["podman", "pull", "--authfile", str(pulled / "auth.json"),
                                            reference], pulled)
                diagnostic["phase"] = "identity"
                observed = ci.captured("image-id", ["podman", "image", "inspect", "--format", "{{.Id}}",
                                                     reference], pulled).read_text().strip()
                ci.require(ci.normalize_image_id(observed) == identity, "Pulled image differs from built image")
                diagnostic["phase"] = "runtime"
                runtime(identity, pulled, project=project)
                diagnostic["phase"] = "layers"
                oci = pulled / "oci"
                ci.captured("export", ["podman", "save", "--format", "oci-dir", "--uncompressed",
                                       "--output", str(oci), identity], pulled)
                layers = ci.inspect_oci(oci, ci.Payloads(pulled / "payloads", ci.variants()), identity)
                ci.require(layers == record["image_layers"], "Pulled layer count differs from build")
            finally:
                (pulled / "auth.json").unlink(missing_ok=True)
        diagnostic["phase"] = "diagnostics"
        scan_diagnostics(private, publication)
        diagnostic["phase"] = "summary"
        summary = dict(schema_version=1, status="PASS", environment="deploy", project=project,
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
    parser.add_argument("--project")
    parser.add_argument("--build-output", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    diagnostic = {"phase": "validation"}
    try:
        if args.check_request:
            ci.require(args.build_output is None and args.output is None, "Invalid request-check arguments")
            selection(optional=True, project=args.project)
            print("Image publication request checked")
        else:
            ci.require(args.build_output is not None and args.output is not None, "Release paths required")
            run(args.build_output, args.output, project=args.project or PROJECT, diagnostic=diagnostic)
            print("Image release verified; checked digest summary retained")
    except Exception as error:
        message = "Image release incomplete; publication may have occurred; raw details suppressed"
        try:
            detail = json.dumps(failure_metadata(error, diagnostic.get("phase")), sort_keys=True)
            ci_secrets.inspect_bytes(detail)
            message += "; " + detail
        except Exception:
            pass
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
