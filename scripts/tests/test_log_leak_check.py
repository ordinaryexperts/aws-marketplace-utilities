"""Operator-side tests for log_leak_check.py with botocore Stubber (no AWS calls)."""
import io
import json
import subprocess

import boto3
import pytest
from botocore.config import Config
from botocore.stub import ANY, Stubber

import log_leak_check as cli
import log_leak_check_lib as lib
import log_leak_check_remote as remote

STACK = "oe-patterns-test-dylan"
ASG = "oe-patterns-test-dylan-AsgAsg-1"
IID = "i-0123456789abcdef0"
IID2 = "i-0fedcba9876543210"
SYS_GROUP = "oe-patterns-test-dylan-AsgSystemLogGroup-x"
APP_GROUP = "oe-patterns-test-dylan-AsgAppLogGroup-x"
CMD = "11111111-2222-3333-4444-555555555555"
SECRET = "S3cr3t-Value-Never-Printed"


# --------------------------------------------------------------------- lib

def test_build_command_runs_program_on_stdin(tmp_path):
    program = "import sys\nprint('ARGS', sys.argv[1:])\nsys.exit(3)\n"
    script = lib.build_command(program, ["--extra-ini", "/etc/a b.conf", "--key-regex", "x|y"])
    assert "set -x" not in script
    res = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
    assert res.returncode == 3
    assert res.stdout.strip() == "ARGS ['--extra-ini', '/etc/a b.conf', '--key-regex', 'x|y']"


def test_build_command_with_real_program_parses():
    script = lib.build_command(lib.read_program(), ["--help"])
    res = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "--extra-ini" in res.stdout
    assert len(script) < 48000  # well inside the SSM document parameter size limit


def test_build_command_rejects_terminator():
    with pytest.raises(ValueError):
        lib.build_command(f"x\n{lib.HEREDOC_TAG}\n", [])


def test_remote_args():
    assert lib.remote_args(["/a.json"], ["/z.conf"], "lic", False, ["/opt/x/.env"]) == [
        "--extra-json", "/a.json", "--extra-ini", "/z.conf", "--extra-env", "/opt/x/.env",
        "--key-regex", "lic", "--no-journal"]
    assert lib.remote_args() == []
    assert lib.remote_args(extra_yaml=["/var/discourse/containers/app.yml"]) == [
        "--extra-yaml", "/var/discourse/containers/app.yml"]
    assert lib.remote_args(extra_text=["/srv/salt.txt"]) == ["--extra-text", "/srv/salt.txt"]


def test_cli_passes_extra_env():
    args = cli.parse_args(["--stack", "s", "--extra-env", "/opt/onyx/.env"])
    assert args.extra_env == ["/opt/onyx/.env"]


def test_cli_passes_extra_yaml():
    args = cli.parse_args(["--stack", "s", "--extra-yaml", "/srv/app.yml"])
    assert args.extra_yaml == ["/srv/app.yml"]


def test_cli_passes_extra_text():
    args = cli.parse_args(["--stack", "s", "--extra-text", "/srv/salt.txt"])
    assert args.extra_text == ["/srv/salt.txt"]


def test_filter_output_suppresses_unknown_lines():
    text = (f"CANDIDATES\t1\tfiles=1\nTraceback (most recent call last):\n  x = '{SECRET}'\n"
            "SHIPPED\tf:password\t/var/log/syslog\t2\n\nSUMMARY\tresult=LEAK\n")
    kept, suppressed = lib.filter_output(text + "failed to run commands: exit status 1\n")
    assert suppressed == 2
    assert all(SECRET not in k for k in kept)
    assert kept[1] == "SHIPPED\tf:password\t/var/log/syslog\t2"


CLEAN = ["SUMMARY\tcandidates=1\tresult=CLEAN", "END\tlines=2\tomitted=0"]
LEAK = ["SUMMARY\tcandidates=1\tresult=LEAK", "SHIPPED\tf:password\t/var/log/syslog\t1",
        "END\tlines=3\tomitted=0"]
INCOMPLETE = ["SUMMARY\tcandidates=1\tresult=INCOMPLETE", "END\tlines=2\tomitted=0"]


@pytest.mark.parametrize("status,rc,lines,expected", [
    ("Success", 0, CLEAN, 0),
    ("Success", 0, CLEAN[:1], 2),       # no END: output cut off or program never finished
    ("Success", 0, [], 2),
    ("Failed", 1, LEAK, 1),
    ("Failed", 1, LEAK[1:2], 1),        # cut off, but a SHIPPED line made it
    ("Failed", 1, [], 2),               # python3 exits 1 on its own errors too
    ("Failed", 1, ["ERROR\tcheck aborted: OSError"], 2),
    ("Failed", 2, INCOMPLETE, 2),
    ("Failed", 127, [], 2),             # python3 missing
    ("TimedOut", -1, [], 2),
    ("Cancelled", -1, [], 2),
])
def test_exit_code_for(status, rc, lines, expected):
    assert lib.exit_code_for(status, rc, lines) == expected


def test_output_complete():
    assert lib.output_complete(CLEAN)
    assert not lib.output_complete(CLEAN[:1])


def test_aggregate():
    assert lib.aggregate([]) == 2
    assert lib.aggregate([0, 0]) == 0
    assert lib.aggregate([0, 2]) == 2
    assert lib.aggregate([2, 1]) == 1


def test_stack_targets():
    res = [
        {"ResourceType": "AWS::AutoScaling::AutoScalingGroup", "PhysicalResourceId": ASG,
         "ResourceStatus": "CREATE_COMPLETE"},
        {"ResourceType": "AWS::Logs::LogGroup", "PhysicalResourceId": SYS_GROUP,
         "ResourceStatus": "CREATE_COMPLETE"},
        {"ResourceType": "AWS::Logs::LogGroup", "PhysicalResourceId": "gone",
         "ResourceStatus": "DELETE_COMPLETE"},
        {"ResourceType": "AWS::S3::Bucket", "PhysicalResourceId": "b",
         "ResourceStatus": "CREATE_COMPLETE"},
    ]
    assert lib.stack_targets(res) == ([ASG], [SYS_GROUP])


def test_reported_streams_and_uncovered():
    lines = [f"SOURCE\tfile\t/var/log/syslog\t{SYS_GROUP}\t{IID}-/var/log/syslog\t1",
             f"SOURCE\tdocker\tweb\t{APP_GROUP}\t{IID}-web\t1"]
    covered = lib.reported_streams(lines)
    streams = {SYS_GROUP: [f"{IID}-/var/log/syslog", f"{IID}-/var/log/other",
                           "i-0old00000000000000-/var/log/syslog"],
               APP_GROUP: [f"{IID}-web", "custom"]}
    got = lib.uncovered_streams(streams, covered, [IID])
    assert [(g, s) for g, s, _ in got] == [
        (APP_GROUP, "custom"),
        (SYS_GROUP, f"{IID}-/var/log/other"),
        (SYS_GROUP, "i-0old00000000000000-/var/log/syslog"),
    ]
    assert "checked instance" in got[1][2]
    assert "not running" in got[2][2]


# --------------------------------------------------------------- orchestration

def _clients():
    cfg = Config(retries={"mode": "standard", "max_attempts": 1})
    kw = dict(region_name="us-east-1", aws_access_key_id="x",
              aws_secret_access_key="x", config=cfg)
    return tuple(boto3.client(s, **kw)
                 for s in ("cloudformation", "autoscaling", "ec2", "ssm", "logs"))


@pytest.fixture
def env():
    clients = _clients()
    stubs = [Stubber(c) for c in clients]
    for s in stubs:
        s.activate()
    yield clients, stubs
    for s in stubs:
        s.assert_no_pending_responses()
        s.deactivate()


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _resources(cfn):
    cfn.add_response("list_stack_resources", {"StackResourceSummaries": [
        {"LogicalResourceId": "AsgAsg", "PhysicalResourceId": ASG,
         "ResourceType": "AWS::AutoScaling::AutoScalingGroup",
         "LastUpdatedTimestamp": "2026-12-25T00:00:00Z", "ResourceStatus": "CREATE_COMPLETE"},
        {"LogicalResourceId": "AsgSystemLogGroup", "PhysicalResourceId": SYS_GROUP,
         "ResourceType": "AWS::Logs::LogGroup",
         "LastUpdatedTimestamp": "2026-12-25T00:00:00Z", "ResourceStatus": "CREATE_COMPLETE"},
    ]}, {"StackName": STACK})


def _asg(asg, ids):
    asg.add_response("describe_auto_scaling_groups", {"AutoScalingGroups": [{
        "AutoScalingGroupName": ASG, "MinSize": 1, "MaxSize": 1, "DesiredCapacity": 1,
        "DefaultCooldown": 300, "AvailabilityZones": ["us-east-1a"],
        "HealthCheckType": "EC2", "CreatedTime": "2026-12-25T00:00:00Z",
        "Instances": [{"InstanceId": i, "AvailabilityZone": "us-east-1a",
                       "LifecycleState": "InService", "HealthStatus": "Healthy",
                       "ProtectedFromScaleIn": False} for i in ids]}]},
        {"AutoScalingGroupNames": [ASG]})


def _ec2(ec2, ids):
    ec2.add_response("describe_instances", {"Reservations": [
        {"Instances": [{"InstanceId": i} for i in ids]}]},
        {"InstanceIds": ids, "Filters": ANY})


def _online(ssm, ids, online=None):
    online = ids if online is None else online
    ssm.add_response("describe_instance_information", {"InstanceInformationList": [
        {"InstanceId": i, "PingStatus": "Online" if i in online else "ConnectionLost"}
        for i in ids]},
        {"Filters": [{"Key": "InstanceIds", "Values": ids}]})


def _streams(logs, streams):
    logs.add_response("describe_log_streams", {"logStreams": [
        {"logStreamName": s} for s in streams]}, {"logGroupName": SYS_GROUP})


def _remote_output(tmp_path, leak):
    """Run the real on-instance program against a fake instance and return its output."""
    sec = tmp_path / "sec"
    sec.mkdir()
    (sec / "instance.json").write_text(json.dumps({"admin_password": SECRET,
                                                   "access_key_id": "AKIAEXAMPLE000000000"}))
    log = tmp_path / "cloud-init-output.log"
    log.write_text(f"+ docker run -e PASSWORD={SECRET}\n" if leak else "ok\n")
    cfg = tmp_path / "agent.json"
    cfg.write_text(json.dumps({"logs": {"logs_collected": {"files": {"collect_list": [
        {"file_path": str(log), "log_group_name": SYS_GROUP,
         "log_stream_name": "{instance_id}-/var/log/cloud-init-output.log"}]}}}}))
    out = io.StringIO()
    args = remote.parse_args(["--secrets-dir", str(sec), "--agent-config", str(cfg),
                              "--no-journal", "--no-auto-files"])
    orig = remote.instance_identity, remote.list_containers
    remote.instance_identity = lambda: remote.Identity(IID, "h")
    remote.list_containers = lambda run=None: (None, [])
    try:
        code = remote.run(args, out)
    finally:
        remote.instance_identity, remote.list_containers = orig
    return code, out.getvalue()


def _send_and_get(ssm, ids, outputs):
    ssm.add_response("send_command", {"Command": {"CommandId": CMD}},
                     {"InstanceIds": ids, "DocumentName": "AWS-RunShellScript",
                      "Comment": ANY, "Parameters": ANY})
    for i in ids:
        ssm.add_client_error("get_command_invocation", "InvocationDoesNotExist",
                             expected_params={"CommandId": CMD, "InstanceId": i})
        status, rc, out, err = outputs[i]
        ssm.add_response("get_command_invocation", {
            "CommandId": CMD, "InstanceId": i, "Status": status, "ResponseCode": rc,
            "StandardOutputContent": out, "StandardErrorContent": err},
            {"CommandId": CMD, "InstanceId": i})


def _go(env, argv=()):
    clients, _ = env
    clock = Clock()
    args = cli.parse_args(["--stack", STACK, *argv])
    return cli.run(args, clients, sleep=clock.sleep, clock=clock)


@pytest.mark.parametrize("leak", [False, True])
def test_run_end_to_end_never_prints_values(env, tmp_path, capsys, leak):
    code, out = _remote_output(tmp_path, leak)
    assert code == (1 if leak else 0)
    assert SECRET not in out
    _, (cfn, asg, ec2, ssm, logs) = env
    _resources(cfn)
    _asg(asg, [IID])
    _ec2(ec2, [IID])
    _online(ssm, [IID])
    # stderr carrying a value must be suppressed, not shown
    err = f"weird stderr {SECRET}\n" + ("failed to run commands: exit status 1\n" if leak else "")
    _send_and_get(ssm, [IID], {IID: ("Success" if not leak else "Failed", code, out, err)})
    _streams(logs, [f"{IID}-/var/log/cloud-init-output.log"])
    rc = _go(env)
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert rc == code
    assert "1 output line(s) outside the expected format were suppressed" in captured.out
    assert "unchecked stream" not in captured.out
    if leak:
        assert "SHIPPED\t" in captured.out and "RESULT LEAK" in captured.out
    else:
        assert "RESULT CLEAN" in captured.out


def test_run_sends_the_program(env, tmp_path):
    _, (cfn, asg, ec2, ssm, logs) = env
    _resources(cfn)
    _asg(asg, [IID])
    _ec2(ec2, [IID])
    _online(ssm, [IID])
    _, out = _remote_output(tmp_path, False)
    sent = {}

    def capture(**kw):
        sent.update(kw)
    clients, _ = env
    clients[3].meta.events.register("provide-client-params.ssm.SendCommand",
                                    lambda params, **kw: capture(**params))
    _send_and_get(ssm, [IID], {IID: ("Success", 0, out, "")})
    _streams(logs, [])
    assert _go(env, ["--extra-ini", "/etc/zulip/zulip-secrets.conf"]) == 0
    command = sent["Parameters"]["commands"][0]
    assert command.startswith("# log_leak_check")
    assert "python3 - --extra-ini /etc/zulip/zulip-secrets.conf <<" in command
    assert "def needles_for" in command
    assert sent["Parameters"]["executionTimeout"] == ["600"]


def test_run_offline_instance_and_uncovered_stream(env, tmp_path, capsys):
    _, (cfn, asg, ec2, ssm, logs) = env
    _resources(cfn)
    _asg(asg, [IID, IID2])
    _ec2(ec2, [IID, IID2])
    _online(ssm, [IID, IID2], online=[IID])
    _, out = _remote_output(tmp_path, False)
    _send_and_get(ssm, [IID], {IID: ("Success", 0, out, "")})
    _streams(logs, [f"{IID}-/var/log/cloud-init-output.log",
                    "i-0old00000000000000-/var/log/syslog"])
    assert _go(env) == 2
    text = capsys.readouterr().out
    assert f"== {IID2}: not online in SSM; not checked" in text
    assert "unchecked stream" in text and "i-0old00000000000000" in text
    assert "RESULT INCOMPLETE" in text


def test_run_no_instances(env, capsys):
    _, (cfn, asg, ec2, ssm, logs) = env
    cfn.add_response("list_stack_resources", {"StackResourceSummaries": []},
                     {"StackName": STACK})
    assert _go(env) == 2
    assert "No running ASG instances" in capsys.readouterr().err


def test_run_timeout_waiting(env, tmp_path, capsys):
    _, (cfn, asg, ec2, ssm, logs) = env
    _resources(cfn)
    _asg(asg, [IID])
    _ec2(ec2, [IID])
    _online(ssm, [IID])
    ssm.add_response("send_command", {"Command": {"CommandId": CMD}})
    # pending until the deadline (timeout + 120 s, polled every 5 s)
    polls = (1 * 60 + 120) // cli.POLL_SECONDS + 1
    for _ in range(polls):
        ssm.add_response("get_command_invocation", {
            "CommandId": CMD, "InstanceId": IID, "Status": "InProgress"},
            {"CommandId": CMD, "InstanceId": IID})
    _streams(logs, [])
    assert _go(env, ["--timeout-minutes", "1"]) == 2
    assert "timed out waiting" in capsys.readouterr().out


def test_cli_imports_no_secrets_manager():
    import inspect
    for mod in (cli, lib, remote):
        src = inspect.getsource(mod)
        assert "secretsmanager" not in src.lower()
        assert "get_secret_value" not in src.lower()
        assert "set -x" not in src.replace("`set -x`", "").replace('"set -x"', "")


def _one_instance(env):
    _, (cfn, asg, ec2, ssm, logs) = env
    _resources(cfn)
    _asg(asg, [IID])
    _ec2(ec2, [IID])
    _online(ssm, [IID])
    return ssm, logs


def test_uncovered_stream_alone_is_incomplete(env, tmp_path, capsys):
    ssm, logs = _one_instance(env)
    code, out = _remote_output(tmp_path, False)
    assert code == 0
    _send_and_get(ssm, [IID], {IID: ("Success", 0, out, "")})
    _streams(logs, [f"{IID}-/var/log/cloud-init-output.log", f"{IID}-/var/log/unknown.log"])
    assert _go(env) == 2
    text = capsys.readouterr().out
    assert f"unchecked stream\t{SYS_GROUP}\t{IID}-/var/log/unknown.log" in text
    assert "RESULT INCOMPLETE" in text


def test_exit_one_without_leak_lines_is_incomplete(env, capsys):
    ssm, logs = _one_instance(env)
    _send_and_get(ssm, [IID], {IID: ("Failed", 1, "", "Traceback (most recent call last):\n")})
    _streams(logs, [])
    assert _go(env) == 2
    assert "RESULT INCOMPLETE" in capsys.readouterr().out


def test_truncated_output_is_incomplete(env, tmp_path, capsys):
    ssm, logs = _one_instance(env)
    _, out = _remote_output(tmp_path, False)
    padding = "".join(f"CANDIDATE\t/opt/oe/patterns/x.json:token_{i:05d}\n" for i in range(800))
    big = (out.split("END\t")[0] + padding)
    assert len(big) > 24000
    truncated = big[:24000]          # what GetCommandInvocation returns
    _send_and_get(ssm, [IID], {IID: ("Success", 0, truncated, "")})
    _streams(logs, [f"{IID}-/var/log/cloud-init-output.log"])
    assert _go(env) == 2
    text = capsys.readouterr().out
    assert "output was cut off" in text
    assert "RESULT INCOMPLETE" in text
