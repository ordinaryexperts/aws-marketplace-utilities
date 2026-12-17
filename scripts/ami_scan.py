#!/usr/bin/env python3
"""Pre-submission AMI vulnerability gate using Amazon Inspector on-demand AMI scan.

Usage: ami_scan.py AMI_ID [--region us-east-1] [--severity CRITICAL,HIGH]
                          [--timeout-minutes 60] [--block-all-paths]

Needs a boto3 new enough to have inspector2:StartOnDemandScan.

Policy: only fixable findings in OS packages (path /var/lib/dpkg/status) block.
Fixable findings from other paths (app lockfiles, vendored binaries) are
REVIEW: printed and counted, but they do not change the exit code. Unfixed
findings are WARN. --block-all-paths makes every fixable finding block.

Exit 0: nothing blocking. 1: blocking findings. 2: scan could not run.
"""
import argparse
import sys
import time

import boto3

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from ami_scan_lib import (
    DEFAULT_SEVERITIES,
    classify,
    failed_hint,
    find_in_progress_scan,
    format_report,
    format_scan_results,
    parse_severities,
    severity_counts,
    start_decision,
)

POLL_SECONDS = 30          # between scan status polls
RETRY_SECONDS = 30         # between StartOnDemandScan retries
RESULT_WAIT_SECONDS = 30   # between re-reads of an empty findings list
RESULT_REREADS = 5
START_ATTEMPTS = 3


def start_scan(inspector, ami_id, sleep=time.sleep):
    """Start a scan. Returns (scan_id, adopted); scan_id is None after printing why not.

    `adopted` is True when a scan was already in progress and is being polled.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            scan_id = inspector.start_on_demand_scan(
                resourceId=ami_id, resourceType="AMI"
            )["scanId"]
            return scan_id, False
        except ClientError as e:
            code = e.response["Error"]["Code"]
            action = start_decision(code, attempt, START_ATTEMPTS)
            if action == "retry":
                print(
                    f"AccessDenied on attempt {attempt}/{START_ATTEMPTS}. The first "
                    "scan in an account creates the Inspector service-linked role "
                    f"and fails once; retrying in {RETRY_SECONDS}s.",
                    file=sys.stderr,
                )
                sleep(RETRY_SECONDS)
            elif action == "adopt":
                items = []
                for page in inspector.get_paginator("list_on_demand_scans").paginate(
                    resourceId=ami_id, resourceType="AMI"
                ):
                    items.extend(page["items"])
                scan_id = find_in_progress_scan(items, ami_id)
                if scan_id:
                    return scan_id, True
                print(f"ConflictException but no in-progress scan found: {e}", file=sys.stderr)
                return None, False
            else:
                print(f"StartOnDemandScan failed ({code}): {e}", file=sys.stderr)
                if code == "AccessDeniedException":
                    print(
                        "Requires inspector2:StartOnDemandScan and "
                        "iam:CreateServiceLinkedRole, and the account must own "
                        "the AMI and its snapshots.",
                        file=sys.stderr,
                    )
                return None, False


def read_results(ec2, ami_id):
    """(findings, ScanResults) as currently visible for the AMI."""
    findings = []
    for page in ec2.get_paginator("get_image_findings").paginate(ImageId=ami_id):
        findings.extend(page["ImageFindings"])
    image = ec2.describe_images(ImageIds=[ami_id])["Images"][0]
    return findings, image.get("ScanResults")


def _run(args, inspector, ec2, sleep, clock):
    scan_id, adopted = start_scan(inspector, args.ami_id, sleep)
    if scan_id is None:
        return 2
    verb = "Polling existing scan" if adopted else "Started scan"
    print(f"{verb} {scan_id} for {args.ami_id}", file=sys.stderr)

    deadline = clock() + args.timeout_minutes * 60
    while True:
        st = inspector.get_on_demand_scan_status(
            scanId=scan_id, resourceId=args.ami_id, resourceType="AMI"
        )
        status = st["scanStatus"]
        reason = st.get("scanStatusReason")
        if status == "SUCCESSFUL":
            break
        if status == "FAILED":
            print(f"Scan failed: {reason}", file=sys.stderr)
            hint = failed_hint(reason)
            if hint:
                print(hint, file=sys.stderr)
            return 2
        if clock() >= deadline:
            print(
                f"Scan timed out after {args.timeout_minutes} min "
                f"(status {status}, reason {reason})",
                file=sys.stderr,
            )
            return 2
        sleep(POLL_SECONDS)

    findings, scan_results = read_results(ec2, args.ami_id)
    rereads = 0
    while not findings and scan_results is None and rereads < RESULT_REREADS:
        rereads += 1
        print(
            f"No results visible yet; re-reading in {RESULT_WAIT_SECONDS}s "
            f"({rereads}/{RESULT_REREADS})",
            file=sys.stderr,
        )
        sleep(RESULT_WAIT_SECONDS)
        findings, scan_results = read_results(ec2, args.ami_id)
    if not findings and scan_results is None:
        print("scan reported SUCCESSFUL but no results are visible", file=sys.stderr)
        return 2

    print(f"ScanResults: {format_scan_results(scan_results)}")
    print(f"Findings by severity: {severity_counts(findings)}")
    blocking, review, warnings = classify(
        findings, args.severities, block_all_paths=args.block_all_paths
    )
    print(format_report(args.ami_id, blocking, review, warnings))
    return 1 if blocking else 0


def run(args, inspector, ec2, sleep=time.sleep, clock=time.monotonic):
    """Run the gate with the given clients. Returns the exit code (0, 1 or 2)."""
    try:
        return _run(args, inspector, ec2, sleep, clock)
    except (ClientError, BotoCoreError, IndexError, KeyError) as e:
        print(f"Scan gate could not complete: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("ami_id")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--severity", default=",".join(DEFAULT_SEVERITIES))
    p.add_argument("--timeout-minutes", type=int, default=60)
    p.add_argument(
        "--block-all-paths",
        action="store_true",
        help="fixable findings from any path block, not only OS packages",
    )
    args = p.parse_args(argv)
    try:
        args.severities = parse_severities(args.severity)
    except ValueError as e:
        p.error(f"--severity: {e}")
    if args.timeout_minutes <= 0:
        p.error("--timeout-minutes must be greater than 0")
    return args


def make_clients(region):
    cfg = Config(retries={"mode": "standard", "max_attempts": 10})
    return (
        boto3.client("inspector2", region_name=region, config=cfg),
        boto3.client("ec2", region_name=region, config=cfg),
    )


def main(argv=None):
    args = parse_args(argv)
    try:
        inspector, ec2 = make_clients(args.region)
    except (ClientError, BotoCoreError) as e:
        print(f"Could not create AWS clients: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if "StartOnDemandScan" not in inspector.meta.service_model.operation_names:
        print(
            f"boto3 {boto3.__version__} has no inspector2:StartOnDemandScan; "
            "run with a current boto3 (pip install -U boto3).",
            file=sys.stderr,
        )
        return 2
    return run(args, inspector, ec2)


if __name__ == "__main__":
    sys.exit(main())
