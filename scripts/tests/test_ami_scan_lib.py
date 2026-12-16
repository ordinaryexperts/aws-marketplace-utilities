from scripts.ami_scan_lib import classify, format_report


def _f(sev, fix, title="CVE-2026-0001 - pkg", paths=("/var/lib/dpkg/status",)):
    return {"SeverityLabel": sev, "FixAvailable": fix, "Title": title, "Paths": list(paths)}


def test_high_with_fix_is_blocking():
    f = _f("high", True)
    assert classify([f]) == ([f], [])


def test_critical_without_fix_is_warning():
    f = _f("critical", False)
    assert classify([f]) == ([], [f])


def test_medium_ignored_by_default():
    assert classify([_f("medium", True)]) == ([], [])


def test_medium_blocking_when_requested():
    f = _f("medium", True)
    assert classify([f], severities=("CRITICAL", "HIGH", "MEDIUM")) == ([f], [])


def test_empty():
    assert classify([]) == ([], [])


def test_severity_case_insensitive():
    lower, upper = _f("high", True), _f("HIGH", True)
    assert classify([lower, upper]) == ([lower, upper], [])


def test_format_report():
    b = _f("high", True, "CVE-1 - a", ("/p1", "/p2"))
    w = _f("critical", False, "CVE-2 - b")
    out = format_report("ami-123", [b], [w])
    assert "ami-123" in out
    assert "BLOCK" in out and "WARN" in out
    assert "CVE-1 - a" in out and "/p1,/p2" in out
    assert "CVE-2 - b" in out


from scripts.ami_scan_lib import start_decision, find_in_progress_scan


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
