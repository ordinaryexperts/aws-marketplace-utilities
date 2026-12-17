import datetime

import pytest

from scripts.ami_scan_lib import (
    classify,
    failed_hint,
    find_in_progress_scan,
    format_report,
    format_scan_results,
    parse_severities,
    score_severity,
    severity_counts,
    severity_of,
    start_decision,
)

DPKG = "/var/lib/dpkg/status"


def _f(sev, fix, title="CVE-2026-0001 - pkg", paths=(DPKG,), score=None):
    f = {"SeverityLabel": sev, "FixAvailable": fix, "Title": title, "Paths": list(paths)}
    if score is not None:
        f["Score"] = score
    return f


# ---- classify: severity and fix ----

def test_high_dpkg_with_fix_is_blocking():
    f = _f("high", True)
    assert classify([f]) == ([f], [], [])


def test_critical_without_fix_is_warning():
    f = _f("critical", False)
    assert classify([f]) == ([], [], [f])


def test_medium_ignored_by_default():
    assert classify([_f("medium", True)]) == ([], [], [])


def test_medium_blocking_when_requested():
    f = _f("medium", True)
    assert classify([f], severities=("CRITICAL", "HIGH", "MEDIUM")) == ([f], [], [])


def test_empty():
    assert classify([]) == ([], [], [])


def test_severity_case_insensitive():
    lower, upper = _f("high", True), _f("HIGH", True)
    assert classify([lower, upper]) == ([lower, upper], [], [])


# ---- classify: path policy ----

def test_lockfile_fixable_is_review_not_blocking():
    f = _f("high", True, paths=("/home/zulip/deployments/x/pnpm-lock.yaml",))
    assert classify([f]) == ([], [f], [])


def test_multiple_paths_with_one_dpkg_blocks():
    f = _f("critical", True, paths=("/srv/app/go.mod", DPKG))
    assert classify([f]) == ([f], [], [])


def test_block_all_paths_restores_old_behaviour():
    f = _f("high", True, paths=("/srv/app/go.mod",))
    assert classify([f], block_all_paths=True) == ([f], [], [])


def test_unfixed_non_dpkg_is_warning():
    f = _f("high", False, paths=("/srv/app/go.mod",))
    assert classify([f]) == ([], [], [f])


def test_missing_fix_paths_title_do_not_crash():
    f = {"SeverityLabel": "HIGH"}
    assert classify([f]) == ([], [], [f])
    f2 = {"SeverityLabel": "HIGH", "FixAvailable": True}
    assert classify([f2]) == ([], [f2], [])
    out = format_report("ami-1", [], [f2], [f])
    assert "REVIEW" in out and "WARN" in out


# ---- severity derivation ----

@pytest.mark.parametrize("score,label", [
    (10.0, "CRITICAL"), (9.0, "CRITICAL"), (8.9, "HIGH"), (7.0, "HIGH"),
    (6.9, "MEDIUM"), (4.0, "MEDIUM"), (3.9, "LOW"), (0.1, "LOW"),
    (0, None), (None, None),
])
def test_score_severity(score, label):
    assert score_severity(score) == label


def test_severity_of_prefers_label_then_score_then_unrated():
    assert severity_of(_f("high", True, score=2.0)) == "HIGH"
    assert severity_of(_f("", True, score=7.5)) == "HIGH"
    assert severity_of({"FixAvailable": True, "Score": 9.8}) == "CRITICAL"
    assert severity_of(_f("", True)) == "UNRATED"


def test_empty_label_with_score_and_fix_blocks():
    f = _f("", True, score=7.5)
    assert classify([f]) == ([f], [], [])


def test_empty_label_without_score_ignored():
    assert classify([_f("", True)]) == ([], [], [])


def test_severity_counts_unrated_bucket():
    fs = [_f("high", True), _f("", True, score=9.1), _f("", True)]
    assert severity_counts(fs) == {"HIGH": 1, "CRITICAL": 1, "UNRATED": 1}


# ---- parse_severities ----

def test_parse_severities_ok():
    assert parse_severities("critical, High") == ("CRITICAL", "HIGH")


@pytest.mark.parametrize("bad", ["", " , ", "SEVERE", "HIGH,BOGUS"])
def test_parse_severities_rejects(bad):
    with pytest.raises(ValueError):
        parse_severities(bad)


# ---- reporting ----

def test_report_line_has_marker_severity_title_paths():
    b = _f("high", True, "CVE-1 - a", ("/p1", "/p2"))
    out = format_report("ami-123", [b], [], [])
    line = next(ln for ln in out.splitlines() if ln.startswith("BLOCK"))
    assert "HIGH" in line and "CVE-1 - a" in line and "/p1,/p2" in line
    assert "ami-123" in out


def test_report_has_all_markers_and_summary():
    b = _f("high", True, "CVE-1 - a")
    r = _f("critical", True, "CVE-3 - c", ("/x/go.mod",))
    w = _f("critical", False, "CVE-2 - b")
    out = format_report("ami-1", [b], [r], [w])
    assert "BLOCK" in out and "REVIEW" in out and "WARN" in out
    lines = out.splitlines()
    summary = next(i for i, ln in enumerate(lines) if ln.startswith("Summary"))
    first_detail = next(i for i, ln in enumerate(lines) if ln.startswith("BLOCK"))
    assert summary < first_detail
    assert "1 blocking, 1 review, 1 warning" in out


def test_report_uses_derived_severity():
    out = format_report("ami-1", [_f("", True, score=9.5)], [], [])
    assert "BLOCK  CRITICAL" in out


def test_format_scan_results():
    assert format_scan_results(None) == "not yet populated"
    when = datetime.datetime(2026, 12, 16, 23, 9, tzinfo=datetime.timezone.utc)
    out = format_scan_results({"HighestFindingSeverityLabel": "high", "FindingScanDate": when})
    assert "2026-12-16T23:09:00+00:00" in out and "datetime" not in out


def test_failed_hint():
    assert "own the AMI" in failed_hint("ACCESS_DENIED")
    assert "cannot vouch" in failed_hint("UNSUPPORTED_OS")
    assert failed_hint("INTERNAL_ERROR") == ""
    assert failed_hint(None) == ""


# ---- start / adopt ----

def test_start_decision_access_denied_retries_then_gives_up():
    assert start_decision("AccessDeniedException", 1, 3) == "retry"
    assert start_decision("AccessDeniedException", 2, 3) == "retry"
    assert start_decision("AccessDeniedException", 3, 3) == "fail"


def test_start_decision_conflict_and_other():
    assert start_decision("ConflictException", 1, 3) == "adopt"
    assert start_decision("ThrottlingException", 1, 3) == "fail"
    assert start_decision("ValidationException", 1, 3) == "fail"


def test_find_in_progress_scan():
    items = [
        {"scanId": "a", "scanStatus": "SUCCESSFUL", "resourceId": "ami-1"},
        {"scanId": "b", "scanStatus": "IN_PROGRESS", "resourceId": "ami-1"},
        {"scanId": "c", "scanStatus": "IN_PROGRESS", "resourceId": "ami-2"},
    ]
    assert find_in_progress_scan(items, "ami-1") == "b"
    assert find_in_progress_scan(items[:1], "ami-1") is None


def test_find_in_progress_scan_only_other_resource():
    items = [{"scanId": "c", "scanStatus": "IN_PROGRESS", "resourceId": "ami-2"}]
    assert find_in_progress_scan(items, "ami-1") is None
