"""Flow tests for ami_scan.run() with botocore Stubber (no AWS calls)."""
import datetime

import boto3
import pytest
from botocore.config import Config
from botocore.stub import Stubber

import ami_scan

AMI = "ami-0123456789abcdef0"
DPKG = "/var/lib/dpkg/status"
NOW = datetime.datetime(2026, 12, 16, 23, 0, tzinfo=datetime.timezone.utc)
RESULTS = {"HighestFindingSeverityLabel": "high", "FindingScanDate": NOW}


def _clients():
    cfg = Config(retries={"mode": "standard", "max_attempts": 1})
    kw = dict(region_name="us-east-1", aws_access_key_id="x",
              aws_secret_access_key="x", config=cfg)
    return boto3.client("inspector2", **kw), boto3.client("ec2", **kw)


@pytest.fixture
def env():
    inspector, ec2 = _clients()
    if "StartOnDemandScan" not in inspector.meta.service_model.operation_names or \
            "GetImageFindings" not in ec2.meta.service_model.operation_names:
        pytest.skip("botocore too old for inspector2 on-demand scan / ec2 GetImageFindings")
    with Stubber(inspector) as si, Stubber(ec2) as se:
        yield inspector, ec2, si, se
        si.assert_no_pending_responses()
        se.assert_no_pending_responses()


class Clock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def _run(env, argv=None, clock=None):
    inspector, ec2, _, _ = env
    clock = clock or Clock()
    args = ami_scan.parse_args([AMI] + (argv or []))
    return ami_scan.run(args, inspector, ec2, sleep=clock.sleep, clock=clock)


def _start(si, scan_id="scan-1"):
    si.add_response("start_on_demand_scan", {"scanId": scan_id},
                    {"resourceId": AMI, "resourceType": "AMI"})


def _status(si, status, reason=None, scan_id="scan-1"):
    r = {"scanId": scan_id, "resourceId": AMI, "resourceType": "AMI", "scanStatus": status, "startedAt": NOW}
    if reason:
        r["scanStatusReason"] = reason
    si.add_response("get_on_demand_scan_status", r,
                    {"scanId": scan_id, "resourceId": AMI, "resourceType": "AMI"})


def _finding(sev="HIGH", fix=True, paths=(DPKG,), title="CVE-1 - pkg"):
    return {"SeverityLabel": sev, "FixAvailable": fix, "Paths": list(paths), "Title": title}


def _findings(se, pages, results=RESULTS, images=True):
    """pages: list of finding lists, one per GetImageFindings page."""
    for i, page in enumerate(pages):
        resp = {"ImageFindings": page}
        if i < len(pages) - 1:
            resp["NextToken"] = f"t{i + 1}"
        exp = {"ImageId": AMI}
        if i:
            exp["NextToken"] = f"t{i}"
        se.add_response("get_image_findings", resp, exp)
    if images:
        img = {"ImageId": AMI}
        if results:
            img["ScanResults"] = results
        se.add_response("describe_images", {"Images": [img]}, {"ImageIds": [AMI]})


def test_failed_scan_exits_2_with_hint(env, capsys):
    _, _, si, _ = env
    _start(si)
    _status(si, "FAILED", "ACCESS_DENIED")
    assert _run(env) == 2
    assert "own the AMI" in capsys.readouterr().err


def test_unsupported_os_hint(env, capsys):
    _, _, si, _ = env
    _start(si)
    _status(si, "FAILED", "UNSUPPORTED_OS")
    assert _run(env) == 2
    assert "cannot vouch" in capsys.readouterr().err


def test_timeout_exits_2(env, capsys):
    _, _, si, _ = env
    _start(si)
    for _ in range(3):
        _status(si, "IN_PROGRESS")
    assert _run(env, ["--timeout-minutes", "1"]) == 2
    assert "timed out" in capsys.readouterr().err


def test_access_denied_three_times_exits_2(env):
    _, _, si, _ = env
    for _ in range(3):
        si.add_client_error("start_on_demand_scan", "AccessDeniedException")
    clock = Clock()
    assert _run(env, clock=clock) == 2
    assert clock.sleeps == [ami_scan.RETRY_SECONDS] * 2


def test_conflict_adopt_review_only_exits_0(env, capsys):
    _, _, si, se = env
    si.add_client_error("start_on_demand_scan", "ConflictException")
    si.add_response("list_on_demand_scans", {"items": [
        {"scanId": "scan-9", "resourceId": AMI, "resourceType": "AMI", "scanStatus": "IN_PROGRESS", "startedAt": NOW}]})
    _status(si, "SUCCESSFUL", scan_id="scan-9")
    _findings(se, [[_finding(paths=("/srv/x/go.mod",))]])
    assert _run(env) == 0
    cap = capsys.readouterr()
    assert "Polling existing scan scan-9" in cap.err
    assert "REVIEW" in cap.out


def test_conflict_adopt_dpkg_block_exits_1(env):
    _, _, si, se = env
    si.add_client_error("start_on_demand_scan", "ConflictException")
    si.add_response("list_on_demand_scans", {"items": [
        {"scanId": "scan-9", "resourceId": AMI, "resourceType": "AMI", "scanStatus": "IN_PROGRESS", "startedAt": NOW}]})
    _status(si, "SUCCESSFUL", scan_id="scan-9")
    _findings(se, [[_finding()]])
    assert _run(env) == 1


def test_block_all_paths_flag(env):
    _, _, si, se = env
    _start(si)
    _status(si, "SUCCESSFUL")
    _findings(se, [[_finding(paths=("/srv/x/go.mod",))]])
    assert _run(env, ["--block-all-paths"]) == 1


def test_started_message(env, capsys):
    _, _, si, se = env
    _start(si)
    _status(si, "SUCCESSFUL")
    _findings(se, [[]])
    assert _run(env) == 0
    assert "Started scan scan-1" in capsys.readouterr().err


def test_conflict_without_in_progress_scan_exits_2(env):
    _, _, si, _ = env
    si.add_client_error("start_on_demand_scan", "ConflictException")
    si.add_response("list_on_demand_scans", {"items": [
        {"scanId": "other", "resourceId": "ami-0other0000000000", "resourceType": "AMI", "scanStatus": "IN_PROGRESS", "startedAt": NOW}]})
    assert _run(env) == 2


def test_two_pages_all_counted(env, capsys):
    _, _, si, se = env
    _start(si)
    _status(si, "SUCCESSFUL")
    _findings(se, [[_finding(title="CVE-A - a")], [_finding(title="CVE-B - b")]])
    assert _run(env) == 1
    out = capsys.readouterr().out
    assert "CVE-A - a" in out and "CVE-B - b" in out
    assert "2 blocking" in out


def test_get_image_findings_error_exits_2(env, capsys):
    _, _, si, se = env
    _start(si)
    _status(si, "SUCCESSFUL")
    se.add_client_error("get_image_findings", "AccessDeniedException")
    assert _run(env) == 2
    assert "GetImageFindings" in capsys.readouterr().err


def test_empty_images_exits_2(env):
    _, _, si, se = env
    _start(si)
    _status(si, "SUCCESSFUL")
    se.add_response("get_image_findings", {"ImageFindings": []}, {"ImageId": AMI})
    se.add_response("describe_images", {"Images": []}, {"ImageIds": [AMI]})
    assert _run(env) == 2


def test_clean_image_with_results_exits_0(env, capsys):
    _, _, si, se = env
    _start(si)
    _status(si, "SUCCESSFUL")
    _findings(se, [[]])
    assert _run(env) == 0
    out = capsys.readouterr().out
    assert "2026-12-16T23:00:00+00:00" in out


def test_empty_and_unpopulated_rereads_then_exits_2(env, capsys):
    _, _, si, se = env
    _start(si)
    _status(si, "SUCCESSFUL")
    for _ in range(6):                        # first read + 5 re-reads
        _findings(se, [[]], results=None)
    clock = Clock()
    assert _run(env, clock=clock) == 2
    assert clock.sleeps == [ami_scan.RESULT_WAIT_SECONDS] * 5
    cap = capsys.readouterr()
    assert "scan reported SUCCESSFUL but no results are visible" in cap.err


def test_results_appear_on_reread(env, capsys):
    _, _, si, se = env
    _start(si)
    _status(si, "SUCCESSFUL")
    _findings(se, [[]], results=None)
    _findings(se, [[_finding()]])
    assert _run(env) == 1


@pytest.mark.parametrize("argv", [
    ["--severity", "SEVERE"], ["--severity", ""], ["--timeout-minutes", "0"],
    ["--timeout-minutes", "-5"],
])
def test_bad_args_exit_2(argv):
    with pytest.raises(SystemExit) as e:
        ami_scan.parse_args([AMI] + argv)
    assert e.value.code == 2


def test_default_args():
    a = ami_scan.parse_args([AMI])
    assert a.severities == ("CRITICAL", "HIGH") and not a.block_all_paths


def test_main_setup_error_exits_2(monkeypatch, capsys):
    from botocore.exceptions import ProfileNotFound

    def boom(*a, **k):
        raise ProfileNotFound(profile="nonexistent-xyz")

    monkeypatch.setattr(ami_scan.boto3, "client", boom)
    assert ami_scan.main([AMI]) == 2
    assert "nonexistent-xyz" in capsys.readouterr().err
