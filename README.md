# aws-marketplace-utilities

Helpful scripts for managing an AWS Marketplace product

## AMI Build Logging

The `ami-ec2-build` target automatically captures build output to timestamped log files in the `logs/` directory:

```bash
make ami-ec2-build TEMPLATE_VERSION=1.0.0
```

This will:
- Display all output to the terminal in real-time
- Save a complete log to `logs/ami-build-YYYYMMDD-HHMMSS.log`

### Recommended .gitignore

Add the following to your project's `.gitignore`:

```
# AMI build logs
logs/
```

## Upgrade Workflow

See [UPGRADE.md](./UPGRADE.md) for the end-to-end process of upgrading the upstream application version in any AWS Marketplace pattern repo that uses `common.mk`.

## Log leak check

`scripts/log_leak_check.py` fails when a deployed stack's secrets appear in what it ships to CloudWatch Logs. Run it directly (there is no make target) against a running stack:

```bash
python3 scripts/log_leak_check.py --stack oe-patterns-<app>-$USER [--region us-east-1]
```

Exit 0: clean. 1: a secret is in a shipped log (`SHIPPED <key> <file> <count>` lines). 2: the check could not run or could not read a shipped source. UPGRADE.md step 4.1.1 makes it a required release step.

Secret values never reach the machine running the script. It sends `scripts/log_leak_check_remote.py` to the stack's instances with SSM Run Command, and that program reads the values from `/opt/oe/patterns/*.json` on the instance and counts them in the files the CloudWatch agent collects (with the agent's filters applied) and in `docker logs` of awslogs-driver containers. Only key names, paths and counts come back. Do not change either script to print, return or hash a value, and do not run them with `set -x`: the SSM agent writes Run Command scripts and their output to `/var/log/amazon/ssm/amazon-ssm-agent.log`, which the patterns ship to CloudWatch.

The check emulates the agent rather than querying CloudWatch Logs: the pattern instance role (cdk-common `asg.py`) can only write to its log groups (`logs:CreateLogStream`, `DescribeLogStreams`, `PutLogEvents`), and adding read access to every customer deployment for a test would widen a production role. The operator side lists the stack's log streams and warns about any that the checked instances do not account for.

Tests: `python3 -m pytest scripts/tests/test_log_leak_check.py scripts/tests/test_log_leak_check_remote.py`.
