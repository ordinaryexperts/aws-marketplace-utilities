"""Pure decision logic for the Inspector on-demand AMI scan gate."""

DEFAULT_SEVERITIES = ("CRITICAL", "HIGH")


def classify(findings, severities=DEFAULT_SEVERITIES):
    """Split findings into (blocking, warnings).

    Only findings whose SeverityLabel (case-insensitive) is in `severities`
    are considered. Those with FixAvailable true block; the rest warn.
    """
    wanted = {s.upper() for s in severities}
    blocking, warnings = [], []
    for f in findings:
        if str(f.get("SeverityLabel", "")).upper() not in wanted:
            continue
        (blocking if f.get("FixAvailable") else warnings).append(f)
    return blocking, warnings


def format_report(ami_id, blocking, warnings):
    lines = [f"AMI scan report for {ami_id}"]
    for marker, items in (("BLOCK", blocking), ("WARN", warnings)):
        for f in items:
            lines.append(
                f"{marker}  {str(f.get('SeverityLabel', '')).upper()}  "
                f"{f.get('Title', '')}  {','.join(f.get('Paths', []))}"
            )
    lines.append(f"{len(blocking)} blocking, {len(warnings)} warning")
    return "\n".join(lines)


def start_decision(error_code, attempt, max_attempts):
    """Decide what to do after StartOnDemandScan raises `error_code`.

    Returns "retry", "adopt" (poll the scan already in progress) or "fail".
    AccessDenied is retried because an account's first scan creates the
    Inspector service-linked role and fails once while doing so.
    """
    if error_code == "AccessDeniedException":
        return "retry" if attempt < max_attempts else "fail"
    if error_code == "ConflictException":
        return "adopt"
    return "fail"


def find_in_progress_scan(items, resource_id):
    """scanId of an IN_PROGRESS scan for resource_id from ListOnDemandScans items."""
    for it in items:
        if it.get("resourceId") == resource_id and it.get("scanStatus") == "IN_PROGRESS":
            return it["scanId"]
    return None
