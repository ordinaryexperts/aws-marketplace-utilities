#!/usr/bin/env python3
"""Post-deploy gate: fail when a pattern stack's secrets are in its shipped logs.

Usage: log_leak_check.py --stack NAME [--region us-east-1]
                         [--extra-json GLOB] [--extra-ini GLOB] [--extra-env GLOB]
                         [--extra-yaml GLOB] [--extra-text GLOB]
                         [--key-regex REGEX] [--no-journal]
                         [--timeout-minutes 10]

The secret values never leave the instance. This script finds the stack's
running ASG instances and sends them log_leak_check_remote.py with SSM Run
Command; that program reads the secrets from /opt/oe/patterns on the
instance and counts them in what the CloudWatch agent ships (agent config
filters emulated) and in the logs of awslogs-driver containers. Only key
names, paths and counts come back. This script never calls Secrets Manager.

It then lists the stack's CloudWatch log streams. A stream that no checked
instance accounts for (for example logs of an instance the ASG has replaced)
was not checked, so it makes the result INCOMPLETE (exit 2).

Output the program prints after SSM's 24,000-character stdout limit is lost;
the program prints decision lines first and ends with an END line, and a
result without END is INCOMPLETE unless it already shows a leak. (SSM's S3
output would avoid the limit, but the pattern instance role cannot write to
S3.)

Exit 0: no secret in shipped logs. 1: a secret is in a shipped log.
2: the check could not run or could not read a shipped source.
"""
import argparse
import sys
import time

import boto3

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from log_leak_check_lib import (
    EXIT_INCOMPLETE,
    SSM_STDOUT_LIMIT,
    TERMINAL_STATUSES,
    aggregate,
    build_command,
    exit_code_for,
    filter_output,
    output_complete,
    read_program,
    remote_args,
    reported_streams,
    stack_targets,
    uncovered_streams,
)

POLL_SECONDS = 5


def find_instances(cfn, autoscaling, ec2, stack):
    """(running instance IDs, log group names) of the stack."""
    resources = []
    for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack):
        resources.extend(page["StackResourceSummaries"])
    asgs, groups = stack_targets(resources)
    if not asgs:
        return [], groups
    ids = []
    for page in autoscaling.get_paginator("describe_auto_scaling_groups").paginate(
        AutoScalingGroupNames=asgs
    ):
        for g in page["AutoScalingGroups"]:
            ids += [i["InstanceId"] for i in g["Instances"]
                    if i["LifecycleState"] == "InService"]
    if not ids:
        return [], groups
    running = []
    for page in ec2.get_paginator("describe_instances").paginate(
        InstanceIds=ids,
        Filters=[{"Name": "instance-state-name", "Values": ["running"]}],
    ):
        for r in page["Reservations"]:
            running += [i["InstanceId"] for i in r["Instances"]]
    return sorted(running), groups


def ssm_online(ssm, instance_ids):
    online = set()
    for page in ssm.get_paginator("describe_instance_information").paginate(
        Filters=[{"Key": "InstanceIds", "Values": list(instance_ids)}]
    ):
        online |= {i["InstanceId"] for i in page["InstanceInformationList"]
                   if i.get("PingStatus") == "Online"}
    return online


def wait_invocation(ssm, command_id, instance_id, deadline, sleep, clock):
    """Final GetCommandInvocation response, or None on timeout."""
    while True:
        try:
            inv = ssm.get_command_invocation(CommandId=command_id, InstanceId=instance_id)
            if inv["Status"] in TERMINAL_STATUSES:
                return inv
        except ClientError as e:
            if e.response["Error"]["Code"] != "InvocationDoesNotExist":
                raise
        if clock() >= deadline:
            return None
        sleep(POLL_SECONDS)


def log_streams(logs, groups):
    out = {}
    for g in groups:
        try:
            streams = []
            for page in logs.get_paginator("describe_log_streams").paginate(logGroupName=g):
                streams += [s["logStreamName"] for s in page["logStreams"]]
            out[g] = streams
        except ClientError as e:
            if e.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
    return out


def print_invocation(instance_id, inv):
    """Print the filtered output of one invocation; return the kept lines."""
    lines, suppressed = filter_output(inv.get("StandardOutputContent"))
    err_lines, err_suppressed = filter_output(inv.get("StandardErrorContent"))
    print(f"== {instance_id}: status {inv['Status']}, exit {inv.get('ResponseCode')}")
    for line in lines + err_lines:
        print(line)
    if suppressed or err_suppressed:
        print(f"WARN\t{instance_id}\t{suppressed + err_suppressed} output line(s) "
              "outside the expected format were suppressed")
    if not output_complete(lines):
        print(f"WARN\t{instance_id}\tthe program's output was cut off or it did not finish "
              f"(no END line; SSM returns the first {SSM_STDOUT_LIMIT} characters of stdout); "
              "lines after the cut were not seen")
    return lines + err_lines


def _run(args, clients, sleep, clock):
    cfn, autoscaling, ec2, ssm, logs = clients
    instances, groups = find_instances(cfn, autoscaling, ec2, args.stack)
    if not instances:
        print(f"No running ASG instances in stack {args.stack}", file=sys.stderr)
        return EXIT_INCOMPLETE
    print(f"Stack {args.stack}: instances {', '.join(instances)}; "
          f"log groups {', '.join(groups) or 'none'}")

    online = ssm_online(ssm, instances)
    codes = [EXIT_INCOMPLETE for i in instances if i not in online]
    for i in instances:
        if i not in online:
            print(f"== {i}: not online in SSM; not checked")
    targets = [i for i in instances if i in online]
    covered = set()
    if targets:
        command = build_command(read_program(), remote_args(
            args.extra_json, args.extra_ini, args.key_regex, args.journal, args.extra_env,
            args.extra_yaml, args.extra_text))
        timeout = args.timeout_minutes * 60
        resp = ssm.send_command(
            InstanceIds=targets,
            DocumentName="AWS-RunShellScript",
            Comment=f"log_leak_check {args.stack}"[:100],
            Parameters={"commands": [command], "executionTimeout": [str(timeout)]},
        )
        command_id = resp["Command"]["CommandId"]
        print(f"SSM command {command_id}")
        deadline = clock() + timeout + 120
        for i in targets:
            inv = wait_invocation(ssm, command_id, i, deadline, sleep, clock)
            if inv is None:
                print(f"== {i}: timed out waiting for the SSM command")
                codes.append(EXIT_INCOMPLETE)
                continue
            lines = print_invocation(i, inv)
            covered |= reported_streams(lines)
            codes.append(exit_code_for(inv["Status"], inv.get("ResponseCode"), lines))

    uncovered = uncovered_streams(log_streams(logs, groups), covered, targets)
    for group, stream, reason in uncovered:
        print(f"WARN\tunchecked stream\t{group}\t{stream}\t{reason}")
    if uncovered:
        # shipped logs nobody checked: the check cannot vouch for the stack
        codes.append(EXIT_INCOMPLETE)

    code = aggregate(codes)
    print({0: "RESULT CLEAN: no stack secret found in shipped logs",
           1: "RESULT LEAK: a stack secret is in shipped logs (see SHIPPED lines)",
           2: "RESULT INCOMPLETE: the check could not cover every shipped source"}[code])
    return code


def run(args, clients, sleep=time.sleep, clock=time.monotonic):
    """Run the gate with (cfn, autoscaling, ec2, ssm, logs) clients; returns 0, 1 or 2."""
    try:
        return _run(args, clients, sleep, clock)
    except (ClientError, BotoCoreError, KeyError, ValueError, OSError) as e:
        print(f"Leak check could not complete: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_INCOMPLETE


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--stack", required=True)
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--extra-json", action="append", default=[],
                   help="extra JSON secrets file on the instance (glob); repeatable")
    p.add_argument("--extra-ini", action="append", default=[],
                   help="extra INI secrets file on the instance (glob); repeatable")
    p.add_argument("--extra-env", action="append", default=[],
                   help="extra KEY=VALUE (.env) secrets file on the instance (glob); repeatable")
    p.add_argument("--extra-yaml", action="append", default=[],
                   help="extra YAML secrets file on the instance (glob); repeatable")
    p.add_argument("--extra-text", action="append", default=[],
                   help="extra plain-text whole-file secrets file on the instance (glob); "
                        "repeatable")
    p.add_argument("--key-regex", default=None,
                   help="extra regex for secret key names, OR-ed with the built-in one")
    p.add_argument("--no-journal", dest="journal", action="store_false",
                   help="skip the informational journal scan")
    p.add_argument("--timeout-minutes", type=int, default=10)
    args = p.parse_args(argv)
    if args.timeout_minutes <= 0:
        p.error("--timeout-minutes must be greater than 0")
    return args


def make_clients(region):
    cfg = Config(retries={"mode": "standard", "max_attempts": 10})
    return tuple(boto3.client(s, region_name=region, config=cfg)
                 for s in ("cloudformation", "autoscaling", "ec2", "ssm", "logs"))


def main(argv=None):
    args = parse_args(argv)
    try:
        clients = make_clients(args.region)
    except (ClientError, BotoCoreError) as e:
        print(f"Could not create AWS clients: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_INCOMPLETE
    return run(args, clients)


if __name__ == "__main__":
    sys.exit(main())
