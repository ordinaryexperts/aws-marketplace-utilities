#!/usr/bin/env python3
"""Pre-submission AMI vulnerability gate using Amazon Inspector on-demand AMI scan.

Usage: ami_scan.py AMI_ID [--region us-east-1] [--severity CRITICAL,HIGH]
                          [--timeout-minutes 60]

Needs a boto3 new enough to have inspector2:StartOnDemandScan.
Exit 0: no blocking findings. 1: blocking findings. 2: scan could not run.
"""
import argparse
import sys
import time

import boto3

from botocore.exceptions import ClientError

from ami_scan_lib import (
    DEFAULT_SEVERITIES,
    classify,
    find_in_progress_scan,
    format_report,
    start_decision,
)

POLL_SECONDS = 30
START_ATTEMPTS = 3


def start_scan(inspector, ami_id):
    """Start a scan; returns scanId, or None after printing why it can't."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return inspector.start_on_demand_scan(
                resourceId=ami_id, resourceType="AMI"
            )["scanId"]
        except ClientError as e:
            code = e.response["Error"]["Code"]
            action = start_decision(code, attempt, START_ATTEMPTS)
            if action == "retry":
                print(
                    f"AccessDenied on attempt {attempt}/{START_ATTEMPTS}. The first "
                    "scan in an account creates the Inspector service-linked role "
                    f"and fails once; retrying in {POLL_SECONDS}s.",
                    file=sys.stderr,
                )
                time.sleep(POLL_SECONDS)
            elif action == "adopt":
                items = []
                for page in inspector.get_paginator("list_on_demand_scans").paginate(
                    resourceId=ami_id, resourceType="AMI"
                ):
                    items.extend(page["items"])
                scan_id = find_in_progress_scan(items, ami_id)
                if scan_id:
                    print(f"Scan already in progress; polling {scan_id}", file=sys.stderr)
                    return scan_id
                print(f"ConflictException but no in-progress scan found: {e}", file=sys.stderr)
                return None
            else:
                print(f"StartOnDemandScan failed ({code}): {e}", file=sys.stderr)
                if code == "AccessDeniedException":
                    print(
                        "Requires inspector2:StartOnDemandScan and "
                        "iam:CreateServiceLinkedRole, and the account must own "
                        "the AMI and its snapshots.",
                        file=sys.stderr,
                    )
                return None


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("ami_id")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--severity", default=",".join(DEFAULT_SEVERITIES))
    p.add_argument("--timeout-minutes", type=int, default=60)
    args = p.parse_args(argv)
    severities = tuple(s.strip().upper() for s in args.severity.split(",") if s.strip())

    inspector = boto3.client("inspector2", region_name=args.region)
    ec2 = boto3.client("ec2", region_name=args.region)
    if "StartOnDemandScan" not in inspector.meta.service_model.operation_names:
        print(
            f"boto3 {boto3.__version__} has no inspector2:StartOnDemandScan; "
            "run with a current boto3 (pip install -U boto3).",
            file=sys.stderr,
        )
        return 2

    scan_id = start_scan(inspector, args.ami_id)
    if scan_id is None:
        return 2
    print(f"Started scan {scan_id} for {args.ami_id}", file=sys.stderr)

    deadline = time.time() + args.timeout_minutes * 60
    while True:
        st = inspector.get_on_demand_scan_status(
            scanId=scan_id, resourceId=args.ami_id, resourceType="AMI"
        )
        status = st["scanStatus"]
        if status == "SUCCESSFUL":
            break
        if status == "FAILED":
            print(f"Scan failed: {st.get('scanStatusReason')}", file=sys.stderr)
            return 2
        if time.time() > deadline:
            print(
                f"Scan timed out after {args.timeout_minutes} min "
                f"(status {status}, reason {st.get('scanStatusReason')})",
                file=sys.stderr,
            )
            return 2
        time.sleep(POLL_SECONDS)

    findings = []
    for page in ec2.get_paginator("get_image_findings").paginate(ImageId=args.ami_id):
        findings.extend(page["ImageFindings"])

    image = ec2.describe_images(ImageIds=[args.ami_id])["Images"][0]
    print(f"ScanResults: {image.get('ScanResults')}")
    counts = {}
    for f in findings:
        k = str(f.get("SeverityLabel", "")).upper()
        counts[k] = counts.get(k, 0) + 1
    print(f"Findings by severity: {counts}")

    blocking, warnings = classify(findings, severities)
    print(format_report(args.ami_id, blocking, warnings))
    return 1 if blocking else 0


if __name__ == "__main__":
    sys.exit(main())
