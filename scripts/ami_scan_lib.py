"""Pure decision logic for the Inspector on-demand AMI scan gate."""

DEFAULT_SEVERITIES = ("CRITICAL", "HIGH")
VALID_SEVERITIES = ("INFORMATIONAL", "LOW", "MEDIUM", "HIGH", "CRITICAL")
DPKG_PATH = "/var/lib/dpkg/status"
UNRATED = "UNRATED"


def score_severity(score):
    """CVSS v3 band for a numeric score, or None when there is no usable score."""
    if not score or score <= 0:
        return None
    if score >= 9.0:
        return "CRITICAL"
    if score >= 7.0:
        return "HIGH"
    if score >= 4.0:
        return "MEDIUM"
    return "LOW"


def severity_of(f):
    """Upper-case severity: SeverityLabel, else derived from Score, else UNRATED."""
    label = str(f.get("SeverityLabel") or "").strip().upper()
    if label:
        return label
    return score_severity(f.get("Score")) or UNRATED


def severity_counts(findings):
    counts = {}
    for f in findings:
        k = severity_of(f)
        counts[k] = counts.get(k, 0) + 1
    return counts


def parse_severities(text):
    """Parse a comma separated severity list; ValueError on empty or unknown values."""
    sevs = tuple(s.strip().upper() for s in text.split(",") if s.strip())
    if not sevs:
        raise ValueError("no severities given")
    bad = [s for s in sevs if s not in VALID_SEVERITIES]
    if bad:
        raise ValueError(
            f"unknown severity {', '.join(bad)}; valid: {', '.join(VALID_SEVERITIES)}"
        )
    return sevs


def is_os_package(f):
    """True when the finding is for a package in the dpkg database."""
    return DPKG_PATH in (f.get("Paths") or [])


def classify(findings, severities=DEFAULT_SEVERITIES, block_all_paths=False):
    """Split findings into (blocking, review, warnings).

    Only findings whose severity (see severity_of) is in `severities` count.
    - fixable and an OS package (a path is the dpkg database): blocking, because
      the build missed an update;
    - fixable from any other path (app lockfiles, vendored binaries): review,
      which is reported but does not fail the gate (blocking when
      `block_all_paths` is set);
    - not fixable: warning.
    """
    wanted = {s.upper() for s in severities}
    blocking, review, warnings = [], [], []
    for f in findings:
        if severity_of(f) not in wanted:
            continue
        if not f.get("FixAvailable"):
            warnings.append(f)
        elif block_all_paths or is_os_package(f):
            blocking.append(f)
        else:
            review.append(f)
    return blocking, review, warnings


def _summary_line(label, items):
    counts = severity_counts(items)
    order = list(VALID_SEVERITIES[::-1]) + [UNRATED]
    parts = [f"{s} {counts[s]}" for s in order if s in counts]
    return f"  {label}: {len(items)}" + (f" ({', '.join(parts)})" if parts else "")


def format_report(ami_id, blocking, review, warnings):
    groups = (("BLOCK", blocking), ("REVIEW", review), ("WARN", warnings))
    lines = [f"AMI scan report for {ami_id}", "Summary"]
    lines += [_summary_line(m, items) for m, items in groups]
    for marker, items in groups:
        for f in items:
            lines.append(
                f"{marker}  {severity_of(f)}  "
                f"{f.get('Title') or ''}  {','.join(f.get('Paths') or [])}"
            )
    lines.append(
        f"{len(blocking)} blocking, {len(review)} review, {len(warnings)} warning"
    )
    return "\n".join(lines)


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


def format_scan_results(scan_results):
    """Printable ScanResults with timestamps as ISO strings."""
    if not scan_results:
        return "not yet populated"
    return str({k: _iso(v) for k, v in scan_results.items()})


FAILED_HINTS = {
    "ACCESS_DENIED": "The account running the scan must own the AMI and its snapshots.",
    "UNSUPPORTED_OS": (
        "Inspector cannot scan this AMI, so the gate cannot vouch for it."
    ),
}


def failed_hint(reason):
    return FAILED_HINTS.get(reason or "", "")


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
