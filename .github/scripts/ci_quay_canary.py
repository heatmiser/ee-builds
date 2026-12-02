#!/usr/bin/env python3
"""Explicit unique-tag Quay qualification; ordinary publishers remain held.

Raw transport logs and OCI data are runner-private and ephemeral. A failed run
may already have published its unique tag. Only guarded metadata is uploadable.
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
import ocp_ee as ee

REPOSITORY = "heatmiser/ee-builds"
REGISTRY = "quay.io/s4v0"
RELEASE = "4.22.22"
BASE = ("quay.io/s4v0/dcm-base-ee@sha256:"
        "57d977006f7b8182d0aa2a90ee089b93fd37d0070f8d568e5be3821d3e9c8204")


def selection():
    event = ci.read_json(Path(os.environ.get("GITHUB_EVENT_PATH", "/nonexistent")))
    inputs = event.get("inputs", {})
    ci.require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
               and os.environ.get("GITHUB_REPOSITORY") == REPOSITORY
               and event.get("repository", {}).get("full_name") == REPOSITORY
               and inputs.get("quay_canary") == "true" and inputs.get("versions") == RELEASE
               and inputs.get("base_image") == BASE, "Require explicit pinned Quay canary selection")
    commit = os.environ.get("GITHUB_SHA", "")
    run, attempt = os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", "")
    ci.require(re.fullmatch(r"[a-f0-9]{40}", commit)
               and re.fullmatch(r"[1-9][0-9]*", run) and re.fullmatch(r"[1-9][0-9]*", attempt),
               "Invalid canary source or run identity")
    return {"commit": commit, "run_id": run + "-" + attempt}


def validate(receipt):
    data = selection()
    ci.require(all(os.environ.get("CI_SECRET_" + name) for name in
                   ("QUAY_USERNAME", "QUAY_PASSWORD", "REDHAT_USERNAME", "REDHAT_PASSWORD", "GITHUB_TOKEN"))
               and os.environ["CI_SECRET_QUAY_USERNAME"] == "s4v0", "Canary credentials missing or wrong namespace")
    record = ci.read_json(receipt)
    ee.validate_receipt(record)
    ci.require(record["release"] == record["selection"] == RELEASE and record["base_image"] == BASE
               and record["commit"] == data["commit"] and record["run_id"] == data["run_id"]
               and record["pr"] == "" and "published_tags" not in record,
               "Canary build receipt differs from selected run")
    head = ee.checked_operation("canary source verification", ["git", "rev-parse", "HEAD"], ee.execute, cwd=ee.ROOT)
    ci.require(head.strip() == data["commit"], "Canary checkout differs from workflow source")
    return record


def login(private):
    ci.captured("login", ["podman", "login", "--authfile", str(private / "auth.json"),
                          "--username", "s4v0", "--password-stdin", "quay.io"], private,
                input=(os.environ["CI_SECRET_QUAY_PASSWORD"] + "\n").encode(), timeout=120)


def runtime(identity, record, private):
    outputs = []
    for stage, command in (("installer", ["openshift-install", "version"]),
                           ("client", ["oc", "version", "--client"])):
        path = ci.captured("runtime-" + stage,
                           ["podman", "run", "--rm", "--pull=never", "--network=none", identity, *command],
                           private, timeout=120)
        outputs.append(path.read_text())
    ci.require(ee.verify_tools(RELEASE, *outputs) == record["release_image"], "Pulled release payload differs")
    labels = ci.read_json(ci.captured("labels", ["podman", "image", "inspect", "--format",
                                                "{{json .Config.Labels}}", identity], private))
    ci.require(isinstance(labels, dict) and labels.get("ocp.version") == RELEASE
               and not labels.get("quay.expires-after"), "Pulled release labels differ")


def scan_diagnostics(private):
    forbidden = ci.variants()
    for directory in (private, private / "resolve-store", private / "pull-store"):
        for pattern in ("*.stdout", "*.stderr"):
            for path in directory.glob(pattern):
                with path.open("rb") as stream:
                    ci.inspect_known(stream, forbidden)


def run(receipt, output):
    record = validate(receipt)
    private = ci.new_private(output)
    try:
        # Reuse the production receipt, immutable-ID tool checks and pre-push
        # all-layer credential gate. The normal two-tag mode is untouched.
        published = ee.publish(receipt, REGISTRY, unique_only=True)
        destination = REGISTRY + "/" + ee.image_name(RELEASE)
        expected_tag = destination + ":" + record["tags"][0]
        ci.require(published.get("published_tags") == [expected_tag], "Unexpected canary publication tags")
        reference = published.get("published_image", "")
        ci.require(re.fullmatch(re.escape(destination) + r"@sha256:[a-f0-9]{64}", reference),
                   "Invalid canary publication digest")
        identity = "sha256:" + ee.normalize_image_id(record["image_id"])
        # A fresh tag pull resolves the remote tag independently of the build
        # store. Its RepoDigests must equal the push-reported manifest digest.
        with store(private, "resolve-store") as resolve:
            try:
                login(resolve)
                ci.captured("resolve-tag", ["podman", "pull", "--authfile", str(resolve / "auth.json"),
                                            expected_tag], resolve)
                digests = ci.read_json(ci.captured("tag-digests", ["podman", "image", "inspect", "--format",
                                                                  "{{json .RepoDigests}}", expected_tag], resolve))
                ci.require(isinstance(digests, list) and digests and all(isinstance(d, str) for d in digests)
                           and set(digests) == {reference}, "Remote tag digest differs from push evidence")
            finally:
                (resolve / "auth.json").unlink(missing_ok=True)
        # A second independent store pulls only by digest, then checks config
        # identity, runtime, labels, config/history and all retained layers.
        with store(private, "pull-store") as pulled:
            try:
                login(pulled)
                ci.captured("pull-digest", ["podman", "pull", "--authfile", str(pulled / "auth.json"),
                                            reference], pulled)
                observed = ci.captured("image-id", ["podman", "image", "inspect", "--format", "{{.Id}}",
                                                     reference], pulled).read_text().strip()
                ci.require("sha256:" + ee.normalize_image_id(observed) == identity,
                           "Pulled image differs from built image")
                runtime(identity, record, pulled)
                oci = pulled / "oci"
                ci.captured("export", ["podman", "save", "--format", "oci-dir", "--uncompressed",
                                       "--output", str(oci), identity], pulled)
                layers = ci.inspect_oci(oci, ci.Payloads(pulled / "payloads", ci.variants()), identity)
            finally:
                (pulled / "auth.json").unlink(missing_ok=True)
        scan_diagnostics(private)
        summary = dict(schema_version=1, status="PASS", environment="deploy", release=RELEASE,
                       source_commit=record["commit"], run_id=record["run_id"], base_image=BASE,
                       tag=expected_tag, reference=reference, image_id=identity, image_layers=layers,
                       unique_tag_publication="PASS", remote_tag_digest="PASS", isolated_digest_pull="PASS",
                       runtime_tools_and_labels="PASS", configuration_history_all_layers="PASS",
                       supplied_deploy_values_and_job_token="PASS", authfile_cleanup="PASS",
                       shared_tags="NOT_PUBLISHED", upstream_generic_scan="NOT_RUN")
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
        for name in ("resolve-store", "pull-store"):
            (private / name / "auth.json").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.validate_only:
            ci.require(args.receipt is None and args.output is None, "Invalid canary validation arguments")
            selection()
            print("Pinned Quay canary selection accepted")
        else:
            ci.require(args.receipt is not None and args.output is not None, "Canary paths required")
            run(args.receipt, args.output)
            print("Quay canary passed; checked summary retained")
    except Exception:
        print("Quay canary incomplete; publication may have occurred; raw details suppressed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
