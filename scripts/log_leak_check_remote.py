#!/usr/bin/env python3
"""On-instance half of log_leak_check.py: count stack secrets in shipped logs.

log_leak_check.py sends this file to a pattern instance with SSM Run Command
(AWS-RunShellScript, `python3 - ARGS` with the program on stdin) and it runs
there as root. It only uses the Python 3 standard library.

1. Candidate secret values come from every JSON file under /opt/oe/patterns
   (string leaves whose key name looks secret, 8 or more characters), from
   INI files such as /etc/zulip/zulip-secrets.conf, and from --extra-json /
   --extra-ini files.
2. Shipped sources are the files the CloudWatch agent config collects (with
   the entry's include/exclude filters applied, as the agent does), their
   rotated copies, and the `docker logs` output of containers that use the
   awslogs logging driver.
3. The boot journal is scanned too and reported as informational only.

The program prints only key names, file paths, container names, log group
and stream names, and counts: never a value. Every line goes through emit(),
which redacts any candidate value as a second line of defence, and every
exception is reported by type name only, so a traceback cannot carry a
value. Do not add `set -x` or print exception messages.

Exit 0: clean. 1: a candidate value is in a shipped source. 2: the check
could not run, or a shipped source could not be read.
"""
import argparse
import configparser
import glob
import gzip
import json
import os
import re
import socket
import subprocess
import sys
from urllib.parse import quote

SECRETS_DIR = "/opt/oe/patterns"
AGENT_CONFIG = "/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json"
AGENT_CONFIG_DIR = "/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.d"
AUTO_INI_FILES = ("/etc/zulip/zulip-secrets.conf",)
MIN_LEN = 8

# Key names whose string values are treated as secrets. Beyond the obvious
# words this matches `key` as a name component (WordPress AUTH_KEY, Zulip
# camo_key, Rails active_record_encryption_primary_key) and salts.
SECRET_KEY_RE = re.compile(
    r"(?i)(pass(word)?|secret|token|private|api[_-]?key|app[_-]?key"
    r"|smtp_password|salt|credential|(^|[_.-])key($|[_.-]))"
)
# Never secrets: AWS access key IDs (they appear in logs legitimately),
# public keys, and references to secrets rather than the secrets.
NOT_SECRET_KEY_RE = re.compile(r"(?i)(access_key_id|public|_arn$|_name$|_path$|_file$|_url$)")

ROTATED_RE = r"(\.\d+|-\d{8,10})(\.gz)?$"

EXIT_CLEAN, EXIT_LEAK, EXIT_INCOMPLETE = 0, 1, 2


# ---------------------------------------------------------------- candidates

def is_secret_key(key, extra_re=None):
    key = str(key)
    if NOT_SECRET_KEY_RE.search(key):
        return False
    return bool(SECRET_KEY_RE.search(key) or (extra_re is not None and extra_re.search(key)))


def json_candidates(data, file_label, extra_re=None):
    """[(label, value)] for secret-looking string leaves of parsed JSON."""
    out = []

    def walk(obj, path, key):
        if isinstance(obj, dict):
            for k, v in obj.items():
                walk(v, f"{path}.{k}" if path else str(k), k)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                walk(v, f"{path}[{i}]", key)
        elif (isinstance(obj, str) and key is not None
              and is_secret_key(key, extra_re) and len(obj) >= MIN_LEN):
            out.append((f"{file_label}:{path}", obj))

    walk(data, "", None)
    return out


def ini_candidates(text, file_label, extra_re=None):
    """[(label, value)] for secret-looking keys of an INI file."""
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    cp.read_string(text)
    out = []
    for section in cp.sections():
        for key, value in cp.items(section, raw=True):
            if is_secret_key(key, extra_re) and value and len(value) >= MIN_LEN:
                out.append((f"{file_label}:[{section}].{key}", value))
    return out


def needles_for(candidates):
    """Search strings for candidates: [(label, needle)], deduplicated.

    Each value is searched raw, and URL-encoded and JSON-escaped when those
    differ (a password inside a connection URL or a JSON log line). A value
    with line breaks (a PEM key) is searched line by line, since logs are
    matched per line. Labels of identical values are joined.
    """
    by_needle = {}
    for label, value in candidates:
        parts = [value]
        if "\n" in value:
            parts = [ln.strip() for ln in value.splitlines()]
            parts = [p for p in parts if len(p) >= MIN_LEN and not p.startswith("-----")]
        for i, part in enumerate(parts):
            base = label if len(parts) == 1 else f"{label}[line {i + 1}]"
            forms = [(base, part)]
            enc = quote(part, safe="")
            if enc != part:
                forms.append((f"{base} [urlencoded]", enc))
            esc = json.dumps(part)[1:-1]
            if esc != part:
                forms.append((f"{base} [json-escaped]", esc))
            for lab, needle in forms:
                if needle in by_needle:
                    if lab not in by_needle[needle]:
                        by_needle[needle].append(lab)
                else:
                    by_needle[needle] = [lab]
    return [(",".join(labels), needle) for needle, labels in by_needle.items()]


# ------------------------------------------------------------------ matching

class Matcher:
    """Counts the lines that contain each needle; never exposes a needle."""

    def __init__(self, needles):
        self.labels = [lab for lab, _ in needles]
        self.needles = [n for _, n in needles]
        # longest first so the alternation prefers whole values
        order = sorted(self.needles, key=len, reverse=True)
        self.any_re = re.compile("|".join(re.escape(n) for n in order)) if order else None

    def hits(self, line):
        """Indexes of needles contained in line."""
        if self.any_re is None or not self.any_re.search(line):
            return []
        return [i for i, n in enumerate(self.needles) if n in line]

    def redact(self, text):
        text = str(text)
        if self.any_re is None:
            return text
        return self.any_re.sub("[redacted]", text)


def compile_filters(entry):
    """[(type, regex)] from a collect_list entry; ValueError if unusable."""
    out = []
    for f in entry.get("filters") or []:
        ftype = str(f.get("type", "")).lower()
        if ftype not in ("include", "exclude"):
            raise ValueError("unknown filter type")
        # The agent uses Go RE2 syntax; \z is the only common difference.
        expr = str(f.get("expression", "")).replace(r"\z", r"\Z")
        out.append((ftype, re.compile(expr)))
    return out


def passes_filters(text, filters):
    """The agent publishes an event only if it passes every filter, in order."""
    for ftype, rx in filters:
        matched = rx.search(text) is not None
        if ftype == "include" and not matched:
            return False
        if ftype == "exclude" and matched:
            return False
    return True


def events(lines, start_re=None):
    """Group lines into agent log events (multi_line_start_pattern)."""
    if start_re is None:
        for ln in lines:
            yield [ln]
        return
    current = []
    for ln in lines:
        if current and start_re.search(ln):
            yield current
            current = []
        current.append(ln)
    if current:
        yield current


def scan_lines(lines, matcher, filters=(), start_re=None):
    """(counts per needle index, lines read, lines the agent would ship)."""
    counts = {}
    total = kept = 0
    for ev in events(lines, start_re):
        total += len(ev)
        if filters and not passes_filters("\n".join(ev), filters):
            continue
        kept += len(ev)
        for ln in ev:
            for i in matcher.hits(ln):
                counts[i] = counts.get(i, 0) + 1
    return counts, total, kept


# ------------------------------------------------------------ agent config

def collect_entries(config):
    """collect_list entries of a parsed CloudWatch agent config."""
    try:
        entries = config["logs"]["logs_collected"]["files"]["collect_list"]
    except (KeyError, TypeError):
        return []
    return [e for e in entries if isinstance(e, dict) and e.get("file_path")]


def stream_name(entry, instance_id, hostname):
    name = entry.get("log_stream_name") or "{instance_id}"
    return (name.replace("{instance_id}", instance_id)
                .replace("{hostname}", hostname)
                .replace("{local_hostname}", hostname))


def rotated_siblings(path, listdir=os.listdir):
    """Rotated copies of path (path.1, path.2.gz, path-20261225)."""
    d, base = os.path.split(path)
    rx = re.compile(re.escape(base) + ROTATED_RE)
    try:
        names = listdir(d or ".")
    except OSError:
        return []
    return sorted(os.path.join(d, n) for n in names if rx.fullmatch(n))


def open_lines(path):
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, "r", encoding="utf-8", errors="replace")


# ------------------------------------------------------------------ output

class Report:
    def __init__(self, matcher, out=None):
        self.matcher = matcher
        self.out = out or sys.stdout
        self.shipped_hits = 0
        self.journal_hits = 0
        self.unchecked = 0
        self.sources = 0

    def emit(self, *fields):
        line = "\t".join(self.matcher.redact(f) for f in fields)
        self.out.write(line + "\n")
        self.out.flush()

    def unchecked_source(self, source, reason):
        self.unchecked += 1
        self.emit("UNCHECKED", source, reason)

    def shipped(self, counts, source):
        for i in sorted(counts):
            self.shipped_hits += counts[i]
            self.emit("SHIPPED", self.matcher.labels[i], source, str(counts[i]))


# -------------------------------------------------------------------- run

def load_candidates(args, problem, extra_re):
    """([(label, value)], files read). problem(path, reason) records a file
    that should have been read and was not."""
    candidates, files_read = [], 0
    json_files = []
    for root, _dirs, files in os.walk(args.secrets_dir):
        json_files += [os.path.join(root, f) for f in files if f.endswith(".json")]
    ini_files = [p for p in AUTO_INI_FILES if os.path.isfile(p)] if args.auto_ini else []
    for patterns, found in ((args.extra_json, json_files), (args.extra_ini, ini_files)):
        for pattern in patterns:
            matches = glob.glob(pattern)
            if not matches:
                problem(pattern, "extra secrets file not found")
            found += matches
    for path in sorted(set(json_files)):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as e:  # noqa: BLE001 - message could quote file content
            problem(path, "secrets file unreadable: " + type(e).__name__)
            continue
        files_read += 1
        candidates += json_candidates(data, path, extra_re)
    for path in sorted(set(ini_files)):
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            candidates += ini_candidates(text, path, extra_re)
        except Exception as e:  # noqa: BLE001
            problem(path, "secrets file unreadable: " + type(e).__name__)
            continue
        files_read += 1
    return candidates, files_read


def load_agent_configs(paths, rep):
    entries = []
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                cfg = json.load(fh)
        except Exception as e:  # noqa: BLE001
            rep.unchecked_source(path, "agent config unreadable: " + type(e).__name__)
            continue
        entries += collect_entries(cfg)
    return entries


def agent_config_paths():
    paths = [AGENT_CONFIG] if os.path.isfile(AGENT_CONFIG) else []
    if os.path.isdir(AGENT_CONFIG_DIR):
        paths += sorted(glob.glob(os.path.join(AGENT_CONFIG_DIR, "*.json")))
    return paths


def scan_file_entries(entries, rep, instance_id, hostname):
    for entry in entries:
        # per entry: a file collected by two entries is shipped under both
        seen = set()
        group = str(entry.get("log_group_name", ""))
        stream = stream_name(entry, instance_id, hostname)
        try:
            filters = compile_filters(entry)
            mlp = entry.get("multi_line_start_pattern")
            start_re = re.compile(mlp) if mlp and mlp != "{timestamp_format}" else None
        except (ValueError, re.error) as e:
            rep.unchecked_source(entry["file_path"], "filters not emulated: " + type(e).__name__)
            continue
        matched = sorted(glob.glob(entry["file_path"], recursive=True))
        rep.emit("SOURCE", "file", entry["file_path"], group, stream, str(len(matched)))
        for path in matched:
            for p in [path] + rotated_siblings(path):
                if p in seen or not os.path.isfile(p):
                    continue
                seen.add(p)
                rep.sources += 1
                try:
                    with open_lines(p) as fh:
                        counts, total, kept = scan_lines(fh, rep.matcher, filters, start_re)
                except Exception as e:  # noqa: BLE001
                    rep.unchecked_source(p, type(e).__name__)
                    continue
                rep.emit("SCANNED", p, f"lines={total}", f"shipped_lines={kept}")
                rep.shipped(counts, p)


def run_cmd_lines(cmd):
    """(lines iterator, finisher) for a command's merged stdout/stderr."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                            errors="replace")
    return proc.stdout, proc.wait


def docker_awslogs_containers(run=subprocess.run):
    """[(name, id, group, stream)] of containers using the awslogs driver.

    None when docker is not installed.
    """
    try:
        ids = run(["docker", "ps", "-aq", "--no-trunc"], capture_output=True,
                  stdin=subprocess.DEVNULL, text=True, check=True).stdout.split()
    except FileNotFoundError:
        return None
    if not ids:
        return []
    info = json.loads(run(["docker", "inspect"] + ids, capture_output=True,
                          stdin=subprocess.DEVNULL, text=True, check=True).stdout)
    out = []
    for c in info:
        log_cfg = (c.get("HostConfig") or {}).get("LogConfig") or {}
        if log_cfg.get("Type") != "awslogs":
            continue
        opts = log_cfg.get("Config") or {}
        out.append((c.get("Name", "").lstrip("/"), c.get("Id", ""),
                    opts.get("awslogs-group", ""), opts.get("awslogs-stream") or c.get("Id", "")))
    return out


def scan_docker(rep):
    try:
        containers = docker_awslogs_containers()
    except Exception as e:  # noqa: BLE001
        rep.unchecked_source("docker", "could not list containers: " + type(e).__name__)
        return
    if containers is None:
        rep.emit("INFO", "docker not installed")
        return
    for name, cid, group, stream in containers:
        rep.emit("SOURCE", "docker", name, group, stream, "1")
        rep.sources += 1
        try:
            lines, wait = run_cmd_lines(["docker", "logs", cid])
            counts, total, _ = scan_lines(lines, rep.matcher)
            rc = wait()
        except Exception as e:  # noqa: BLE001
            rep.unchecked_source("docker:" + name, type(e).__name__)
            continue
        rep.shipped(counts, "docker:" + name)
        if rc != 0:
            # e.g. dual logging disabled: the shipped log cannot be read here
            rep.unchecked_source("docker:" + name, f"docker logs exit {rc}")
            continue
        rep.emit("SCANNED", "docker:" + name, f"lines={total}", f"shipped_lines={total}")


def scan_journal(rep):
    try:
        lines, wait = run_cmd_lines(["journalctl", "-b", "--no-pager", "-o", "cat"])
        counts, total, _ = scan_lines(lines, rep.matcher)
        rc = wait()
    except FileNotFoundError:
        rep.emit("INFO", "journalctl not installed")
        return
    except Exception as e:  # noqa: BLE001
        rep.emit("INFO", "journal not scanned: " + type(e).__name__)
        return
    rep.emit("INFO", f"journal lines={total} exit={rc} (informational: shipped only via files such as syslog)")
    for i in sorted(counts):
        rep.journal_hits += counts[i]
        rep.emit("JOURNAL", rep.matcher.labels[i], str(counts[i]))


def instance_identity():
    iid = "unknown-instance"
    try:
        with open("/var/lib/cloud/data/instance-id", encoding="utf-8") as fh:
            iid = fh.read().strip() or iid
    except OSError:
        pass
    return iid, socket.gethostname()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--secrets-dir", default=SECRETS_DIR)
    p.add_argument("--extra-json", action="append", default=[],
                   help="extra JSON secrets file (glob); repeatable")
    p.add_argument("--extra-ini", action="append", default=[],
                   help="extra INI secrets file (glob); repeatable")
    p.add_argument("--no-auto-ini", dest="auto_ini", action="store_false",
                   help="do not read known INI secrets files such as zulip-secrets.conf")
    p.add_argument("--key-regex", default=None,
                   help="extra regex for secret key names, OR-ed with the built-in one")
    p.add_argument("--agent-config", action="append", default=None,
                   help="CloudWatch agent JSON config; repeatable (default: the "
                        "agent's etc/amazon-cloudwatch-agent.json and .d/*.json)")
    p.add_argument("--no-journal", dest="journal", action="store_false")
    return p.parse_args(argv)


def run(args, out=None):
    out = out or sys.stdout
    extra_re = re.compile(args.key_regex) if args.key_regex else None
    problems = []
    candidates, files_read = load_candidates(
        args, lambda path, reason: problems.append((path, reason)), extra_re)
    matcher = Matcher(needles_for(candidates))
    rep = Report(matcher, out)
    for path, reason in problems:
        rep.unchecked_source(path, reason)
    labels = sorted({lab for lab, _ in candidates})
    rep.emit("CANDIDATES", str(len(labels)), f"files={files_read}")
    for lab in labels:
        rep.emit("CANDIDATE", lab)
    if not candidates:
        rep.emit("SUMMARY", "candidates=0", "result=INCOMPLETE",
                 f"no candidate secrets found under {args.secrets_dir}")
        return EXIT_INCOMPLETE

    instance_id, hostname = instance_identity()
    configs = args.agent_config if args.agent_config is not None else agent_config_paths()
    if not configs:
        rep.unchecked_source(AGENT_CONFIG, "no CloudWatch agent config")
    entries = load_agent_configs(configs, rep)
    scan_file_entries(entries, rep, instance_id, hostname)
    scan_docker(rep)
    if args.journal:
        scan_journal(rep)
    if rep.sources == 0:
        rep.unchecked_source("shipped logs", "no shipped log file or awslogs container found")

    if rep.shipped_hits:
        result, code = "LEAK", EXIT_LEAK
    elif rep.unchecked:
        result, code = "INCOMPLETE", EXIT_INCOMPLETE
    else:
        result, code = "CLEAN", EXIT_CLEAN
    rep.emit("SUMMARY", f"candidates={len(labels)}", f"sources={rep.sources}",
             f"shipped_hits={rep.shipped_hits}", f"journal_hits={rep.journal_hits}",
             f"unchecked={rep.unchecked}", f"result={result}")
    return code


def main(argv=None):
    try:
        return run(parse_args(argv))
    except SystemExit:
        raise
    except BaseException as e:  # noqa: BLE001 - never let a traceback print values
        sys.stdout.write(f"ERROR\tcheck aborted: {type(e).__name__}\n")
        return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())
