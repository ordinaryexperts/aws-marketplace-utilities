"""Pure logic for the operator side of log_leak_check.py.

Nothing here ever sees a secret value: the values stay on the instance, and
the operator only handles key names, paths, stream names and counts.
"""
import os
import re
import shlex

REMOTE_PROGRAM = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "log_leak_check_remote.py")
HEREDOC_TAG = "OE_LOG_LEAK_CHECK_EOF"

# First tab-separated field of every line the on-instance program prints.
# Any other output line is suppressed rather than shown to the operator.
OUTPUT_TOKENS = ("CANDIDATES", "CANDIDATE", "SOURCE", "SCANNED", "SHIPPED",
                 "JOURNAL", "UNCHECKED", "INFO", "SUMMARY", "ERROR", "END")

# GetCommandInvocation returns only this much of stdout.
SSM_STDOUT_LIMIT = 24000

# The SSM agent appends this to stderr when the script exits non-zero.
SSM_EXIT_LINE = re.compile(r"failed to run commands: exit status \d+")

TERMINAL_STATUSES = ("Success", "Failed", "TimedOut", "Cancelled")

EXIT_CLEAN, EXIT_LEAK, EXIT_INCOMPLETE = 0, 1, 2


def read_program(path=REMOTE_PROGRAM):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def remote_args(extra_json=(), extra_ini=(), key_regex=None, journal=True, extra_env=(),
                extra_yaml=(), extra_text=()):
    args = []
    for p in extra_json:
        args += ["--extra-json", p]
    for p in extra_ini:
        args += ["--extra-ini", p]
    for p in extra_env:
        args += ["--extra-env", p]
    for p in extra_yaml:
        args += ["--extra-yaml", p]
    for p in extra_text:
        args += ["--extra-text", p]
    if key_regex:
        args += ["--key-regex", key_regex]
    if not journal:
        args.append("--no-journal")
    return args


def build_command(program, args):
    """Shell script for AWS-RunShellScript: the program on python3's stdin.

    No `set -x`: the script must not trace anything.
    """
    if HEREDOC_TAG in program:
        raise ValueError("program contains the heredoc terminator")
    quoted = " ".join(shlex.quote(a) for a in args)
    return (
        "# log_leak_check: prints key names, paths and counts, never values\n"
        f"python3 - {quoted} <<'{HEREDOC_TAG}'\n"
        f"{program.rstrip()}\n"
        f"{HEREDOC_TAG}\n"
    )


def filter_output(text):
    """(lines in the program's output grammar, count of suppressed lines).

    A line the program would never print (shell noise, a stray traceback)
    is dropped, in case it quotes something it should not.
    """
    kept, suppressed = [], 0
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        if line.split("\t", 1)[0] in OUTPUT_TOKENS:
            kept.append(line)
        elif SSM_EXIT_LINE.fullmatch(line.strip()):
            continue
        else:
            suppressed += 1
    return kept, suppressed


def reported_streams(lines):
    """{(log group, stream)} the program says it checked."""
    out = set()
    for line in lines:
        f = line.split("\t")
        if f[0] == "SOURCE" and len(f) >= 5:
            out.add((f[3], f[4]))
    return out


def _first(line):
    return line.split("\t", 1)[0]


def output_complete(lines):
    """True when the program's last line, END, arrived (output not cut off)."""
    return bool(lines) and _first(lines[-1]) == "END"


def reports_leak(lines):
    return any(_first(ln) == "SHIPPED" or
               (_first(ln) == "SUMMARY" and "result=LEAK" in ln.split("\t"))
               for ln in lines)


def exit_code_for(status, response_code, lines):
    """Exit code for one instance's invocation.

    LEAK needs a SHIPPED line or a LEAK summary (python3 also exits 1 on
    its own errors); CLEAN needs exit 0, a CLEAN summary and the END line.
    """
    if status not in ("Success", "Failed"):
        return EXIT_INCOMPLETE
    if reports_leak(lines):
        return EXIT_LEAK
    clean = any(_first(ln) == "SUMMARY" and "result=CLEAN" in ln.split("\t") for ln in lines)
    if response_code == EXIT_CLEAN and clean and output_complete(lines):
        return EXIT_CLEAN
    return EXIT_INCOMPLETE


def aggregate(codes):
    """1 if any instance leaked, else 2 if any could not be checked, else 0."""
    if not codes:
        return EXIT_INCOMPLETE
    if EXIT_LEAK in codes:
        return EXIT_LEAK
    if any(c != EXIT_CLEAN for c in codes):
        return EXIT_INCOMPLETE
    return EXIT_CLEAN


def stack_targets(resources):
    """(ASG names, log group names) from ListStackResources summaries."""
    asgs, groups = [], []
    for r in resources:
        if not r.get("PhysicalResourceId") or r.get("ResourceStatus", "").startswith("DELETE"):
            continue
        if r["ResourceType"] == "AWS::AutoScaling::AutoScalingGroup":
            asgs.append(r["PhysicalResourceId"])
        elif r["ResourceType"] == "AWS::Logs::LogGroup":
            groups.append(r["PhysicalResourceId"])
    return asgs, groups


def uncovered_streams(streams_by_group, covered, checked_instances):
    """[(group, stream, reason)] for stack log streams no check accounted for.

    Streams named after an instance that was not checked (one the ASG has
    since replaced) hold logs that no longer exist on any instance.
    """
    out = []
    for group in sorted(streams_by_group):
        for stream in sorted(streams_by_group[group]):
            if (group, stream) in covered:
                continue
            if any(stream.startswith(i) for i in checked_instances):
                reason = "not in the agent config or awslogs containers of a checked instance"
            elif stream.startswith("i-"):
                reason = "from an instance that is not running; not checked"
            else:
                reason = "not accounted for by any checked instance"
            out.append((group, stream, reason))
    return out
