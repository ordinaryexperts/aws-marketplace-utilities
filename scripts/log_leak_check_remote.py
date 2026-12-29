#!/usr/bin/env python3
"""On-instance half of log_leak_check.py: count stack secrets in shipped logs.

log_leak_check.py sends this file to a pattern instance with SSM Run Command
(AWS-RunShellScript, `python3 - ARGS` with the program on stdin) and it runs
there as root. It uses the Python 3 standard library, plus PyYAML (which
cloud-init installs on every pattern AMI) for YAML secrets files.

1. Candidate secret values come from every JSON file under /opt/oe/patterns
   (string leaves whose key name, or a parent's, looks secret; 8 or more
   characters; never an AWS access key ID), from known secrets files such as
   /etc/zulip/zulip-secrets.conf (INI), /opt/onyx/.env (KEY=VALUE) and
   /var/discourse/containers/app.yml (YAML), and from --extra-json /
   --extra-ini / --extra-env / --extra-yaml / --extra-text files. Plain-text
   whole-file secrets (Drupal's hash_salt in salt.txt) are read from every
   *.txt file under /opt/oe/patterns whose stem, with '-' as '_', is a
   secret key name (salt.txt yes; hostname.txt, secret-arn.txt no); a text
   file is one value, or one value per line when it has several lines.
   Without PyYAML a YAML file is reported UNCHECKED, so the result is
   INCOMPLETE, never CLEAN.
2. Shipped sources are the files the CloudWatch agent config collects (with
   the entry's include/exclude filters applied, as the agent does), their
   rotated copies, and the `docker logs` output of containers that use the
   awslogs logging driver.
3. The boot journal is scanned too and reported as informational only.

The program prints only key names, file paths, container names, log group
and stream names, and counts: never a value. Every line goes through
Report.emit(), which redacts any candidate value as a second line of
defence; JSON/INI keys that are not secret-looking names are shown by
position, not by name; every exception is reported by type name only, so a
traceback cannot carry a value. Do not add `set -x` or print exception
messages. The SSM agent writes this program's output to
amazon-ssm-agent.log, which the patterns ship to CloudWatch.

Output is buffered and printed decision lines first (SUMMARY, SHIPPED,
UNCHECKED, ERROR), then SOURCE lines, then the rest, within OUTPUT_BUDGET
characters (SSM returns only the first 24,000). The last line is END; the
operator treats output without it as cut off.

Exit 0: clean. 1: a candidate value is in a shipped source. 2: the check
could not run, or a shipped source could not be read or emulated.
"""
import argparse
import codecs
import configparser
import fnmatch
import glob
import gzip
import json
import os
import re
import socket
import subprocess
import sys
from urllib.parse import quote, quote_plus

try:
    import yaml as _yaml
except ImportError:  # the program still runs; YAML files are then UNCHECKED
    _load_yaml = None
else:
    def _load_yaml(text):
        return _yaml.safe_load(text)

SECRETS_DIR = "/opt/oe/patterns"
AGENT_CONFIG = "/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json"
AGENT_CONFIG_DIR = "/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.d"
# Secrets files read when present: (path, format)
AUTO_FILES = (("/etc/zulip/zulip-secrets.conf", "ini"), ("/opt/onyx/.env", "env"),
              ("/var/discourse/containers/app.yml", "yaml"))
MIN_LEN = 8
OUTPUT_BUDGET = 22000

# Key names whose string values are treated as secrets, matched against the
# key in snake_case (camelCase is split first). Besides the obvious words,
# `key`, `pwd`, `jwt` and `dsn` match as name components (WordPress
# AUTH_KEY, Zulip camo_key, Rails *_primary_key, signingKey, SENTRY_DSN).
SECRET_KEY_RE = re.compile(
    r"(?i)(pass(word)?|secret|token|private|api[_-]?key|app[_-]?key"
    r"|smtp_password|salt|credential|(^|[_.-])(key|pwd|jwt|dsn)($|[_.-]))"
)
# Never secrets: AWS access key IDs, public keys, IDs, and references to
# secrets rather than the secrets.
NOT_SECRET_KEY_RE = re.compile(
    r"(?i)(access_key_id|public|(^|_)id$|_arn$|_name$|_path$|_file$|_url$)")
# An AWS access key ID is an identifier that appears in logs legitimately
# (Zulip's s3_key, Pixelfed's SES_KEY), whatever its key is called.
ACCESS_KEY_ID_RE = re.compile(r"(AKIA|ASIA)[A-Z0-9]{16}")

ROTATED_RE = re.compile(r"(.+?)(\.\d+|-\d{8,10})(\.gz)?")
MAGIC_RE = re.compile(r"[*?[]")
TAG_RE = re.compile(r"\{\{\s*\.(\w+)\s*\}\}")

EXIT_CLEAN, EXIT_LEAK, EXIT_INCOMPLETE = 0, 1, 2


# ---------------------------------------------------------------- candidates

def _snake(key):
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(key)).lower()


def is_excluded_key(key):
    return bool(NOT_SECRET_KEY_RE.search(_snake(key)))


def is_secret_key(key, extra_re=None):
    if is_excluded_key(key):
        return False
    k = _snake(key)
    return bool(SECRET_KEY_RE.search(k) or
                (extra_re is not None and (extra_re.search(str(key)) or extra_re.search(k))))


def keep_value(value):
    return (isinstance(value, str) and len(value) >= MIN_LEN
            and not ACCESS_KEY_ID_RE.fullmatch(value))


def _shown(key, index, extra_re):
    """A key as printed in a label: its name only when it is a secret name."""
    return str(key) if is_secret_key(key, extra_re) else f"#{index}"


def json_candidates(data, file_label, extra_re=None):
    """[(label, value)] for secret string leaves of parsed JSON.

    A leaf is secret when its key, or any parent key, is a secret name and
    its own key is not excluded (access_key_id, public, *_id, ...).
    """
    out = []

    def walk(obj, path, key, inherited):
        if isinstance(obj, dict):
            for i, (k, v) in enumerate(obj.items()):
                shown = _shown(k, i, extra_re)
                walk(v, f"{path}.{shown}" if path else shown, k,
                     inherited or is_secret_key(k, extra_re))
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                walk(v, f"{path}[{i}]", key, inherited)
        elif (key is not None and keep_value(obj) and not is_excluded_key(key)
              and (inherited or is_secret_key(key, extra_re))):
            out.append((f"{file_label}:{path}", obj))

    walk(data, "", None, False)
    return out


def ini_candidates(text, file_label, extra_re=None):
    """[(label, value)] for secret keys of an INI file (section names inherit)."""
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    cp.read_string(text)
    out = []
    for si, section in enumerate(cp.sections()):
        inherited = is_secret_key(section, extra_re)
        shown = _shown(section, si, extra_re)
        for ki, (key, value) in enumerate(cp.items(section, raw=True)):
            if (keep_value(value) and not is_excluded_key(key)
                    and (inherited or is_secret_key(key, extra_re))):
                out.append((f"{file_label}:[{shown}].{_shown(key, ki, extra_re)}", value))
    return out


def _env_value(raw):
    raw = raw.strip()
    if raw[:1] in ("'", '"'):
        q = raw[0]
        out, i = [], 1
        while i < len(raw):
            c = raw[i]
            if q == '"' and c == "\\" and i + 1 < len(raw):
                out.append(raw[i + 1])
                i += 2
                continue
            if c == q:
                return "".join(out)
            out.append(c)
            i += 1
        return raw[1:]  # unterminated quote: take the rest of the line
    return re.split(r"\s+#", raw, maxsplit=1)[0].rstrip()


def env_candidates(text, file_label, extra_re=None):
    """[(label, value)] for secret keys of a KEY=VALUE (.env) file."""
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export ") or s.startswith("export\t"):
            s = s[7:].lstrip()
        if "=" not in s:
            continue
        key, raw = s.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", key) or not is_secret_key(key, extra_re):
            continue
        value = _env_value(raw)
        if keep_value(value):
            out.append((f"{file_label}:{key}", value))
    return out


def _forms(part):
    """[(suffix, needle)]: the ways a value is commonly written into a log."""
    forms = [("", part)]
    up = quote(part, safe="")
    forms += [(" [urlencoded]", up),
              (" [urlencoded-lower]", re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), up)),
              (" [form-encoded]", quote_plus(part, safe=""))]
    js = json.dumps(part, ensure_ascii=False)[1:-1]
    ja = json.dumps(part)[1:-1]
    forms += [(" [json-escaped]", js), (" [json-ascii]", ja),
              (" [php-json]", ja.replace("/", "\\/")),
              (" [go-json]", js.replace("&", "\\u0026").replace("<", "\\u003c")
               .replace(">", "\\u003e"))]
    return forms


def needles_for(candidates):
    """Search strings for candidates: [(label, needle)], deduplicated.

    Each value is searched raw and in the URL, form, JSON, PHP-JSON and
    Go-JSON encodings that differ from it. A value with line breaks (a PEM
    key) is searched line by line, since logs are matched per line. Labels
    of identical needles are joined.
    """
    by_needle = {}
    for label, value in candidates:
        parts = [value]
        if "\n" in value:
            parts = [ln.strip() for ln in value.splitlines()]
            parts = [p for p in parts if len(p) >= MIN_LEN and not p.startswith("-----")]
        for i, part in enumerate(parts):
            base = label if len(parts) == 1 else f"{label}[line {i + 1}]"
            for suffix, needle in _forms(part):
                if suffix and needle == part:
                    continue
                lab = base + suffix
                labels = by_needle.setdefault(needle, [])
                if lab.split(" [")[0] in [x.split(" [")[0] for x in labels]:
                    continue  # same value, another encoding that came out identical
                labels.append(lab)
    return [(",".join(labels), needle) for needle, labels in by_needle.items()]


# ------------------------------------------------------------------ matching

class Matcher:
    """Counts the lines that contain each needle; never exposes a needle."""

    def __init__(self, needles):
        self.labels = [lab for lab, _ in needles]
        self.needles = [n for _, n in needles]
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


def re2_problem(expr):
    """Why expr may match differently in Go RE2 than in Python re, or None.

    The shared subset: literals, classes without POSIX [:name:] forms,
    \\d \\w \\s \\b (ASCII in RE2; compiled with re.ASCII here), groups (?:),
    (?P<name>), inline flags i, m, s, greedy and lazy quantifiers, \\A, \\z.
    Not allowed: other flags (RE2 (?U) is ungreedy, Python's is Unicode),
    Unicode classes, lookaround, backreferences, atomic groups, possessive
    quantifiers, {,n}, \\Q..\\E, \\C, and Python's \\Z.
    Known remaining difference: (?i) folds only ASCII here, all of Unicode
    in RE2 (e.g. the Kelvin sign); \\s also matches \\v here.
    """
    i, n, in_class = 0, len(expr), False
    while i < n:
        c = expr[i]
        if c == "\\":
            nxt = expr[i + 1:i + 2]
            if nxt and nxt in "123456789":
                return "backreference"
            if nxt in ("p", "P"):
                return "Unicode class"
            if nxt in ("Q", "E", "C", "Z", "G", "X", "R", "K"):
                return f"escape \\{nxt}"
            i += 2
            continue
        if in_class:
            if expr.startswith("[:", i):
                return "POSIX class"
            if c == "]":
                in_class = False
            i += 1
            continue
        if c == "[":
            in_class = True
            i += 1
            if expr[i:i + 1] == "^":
                i += 1
            if expr[i:i + 1] == "]":
                i += 1
            continue
        if c == "(" and expr[i + 1:i + 2] == "?":
            rest = expr[i + 2:]
            if not (rest.startswith(":") or rest.startswith("P<")):
                m = re.match(r"([a-zA-Z]*)(?:-([a-zA-Z]*))?[:)]", rest)
                if not m or not (m.group(1) or m.group(2)):
                    return "group type"
                if set((m.group(1) or "") + (m.group(2) or "")) - set("ims"):
                    return "inline flag"
        if c == "{" and expr[i + 1:i + 2] == ",":
            return "{,n} quantifier"
        if c in "*+?}" and expr[i + 1:i + 2] == "+":
            return "possessive quantifier"
        i += 1
    return None


def compile_filters(entry):
    """[(type, regex)] from a collect_list entry; ValueError if not emulable."""
    out = []
    filters = entry.get("filters") or []
    if not isinstance(filters, list):
        raise ValueError("filters is not a list")
    for f in filters:
        ftype = str(f.get("type", "")).lower()
        if ftype not in ("include", "exclude"):
            raise ValueError("unknown filter type")
        expr = f.get("expression", "")
        if not isinstance(expr, str):
            raise ValueError("expression is not a string")
        problem = re2_problem(expr)
        if problem:
            raise ValueError("regex outside the RE2/Python subset: " + problem)
        # RE2's \z is Python's \Z (an escaped backslash before z is left alone)
        py = re.sub(r"(\\\\)|\\z", lambda m: m.group(1) or r"\Z", expr)
        try:
            out.append((ftype, re.compile(py, re.ASCII)))
        except re.error:
            raise ValueError("regex does not compile") from None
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


def scan_lines(lines, matcher, filters=()):
    """(counts per needle index, lines read, lines the agent would ship).

    Line endings are stripped first, as the agent does. Callers must not
    pass filters for entries with multi_line_start_pattern: those events
    span lines and are not emulated.
    """
    counts = {}
    total = kept = 0
    for ln in lines:
        ln = ln.rstrip("\r\n")
        total += 1
        if filters and not passes_filters(ln, filters):
            continue
        kept += 1
        for i in matcher.hits(ln):
            counts[i] = counts.get(i, 0) + 1
    return counts, total, kept


# ------------------------------------------------------------ agent config

def collect_entries(config):
    """collect_list entries of a parsed agent config, with the logs-level
    log_stream_name default (else {instance_id}) filled in."""
    try:
        logs = config["logs"]
        entries = logs["logs_collected"]["files"]["collect_list"]
        default = logs.get("log_stream_name") or "{instance_id}"
    except (KeyError, TypeError, AttributeError):
        return []
    out = []
    for e in entries if isinstance(entries, list) else []:
        if isinstance(e, dict) and "file_path" in e:
            e = dict(e)
            e.setdefault("log_stream_name", default)
            if e["log_stream_name"] in (None, ""):
                e["log_stream_name"] = default
            out.append(e)
    return out


def imds(path, timeout=2):
    """An EC2 instance metadata value (IMDSv2), or "" when unavailable."""
    import urllib.request
    base = "http://169.254.169.254/latest/"
    try:
        req = urllib.request.Request(base + "api/token", method="PUT", headers={
            "X-aws-ec2-metadata-token-ttl-seconds": "60"})
        token = urllib.request.urlopen(req, timeout=timeout).read().decode()
        req = urllib.request.Request(base + "meta-data/" + path,
                                     headers={"X-aws-ec2-metadata-token": token})
        return urllib.request.urlopen(req, timeout=timeout).read().decode().strip()
    except Exception:  # noqa: BLE001
        return ""


class Identity:
    """Values for the agent's stream name placeholders; IMDS only on demand."""

    def __init__(self, instance_id, hostname, imds=imds):
        self.instance_id = instance_id
        self.hostname = hostname
        self._imds = imds
        self._cache = {}

    def meta(self, path):
        if path not in self._cache:
            self._cache[path] = self._imds(path)
        return self._cache[path]


def stream_name(entry, ident):
    name = entry.get("log_stream_name")
    if not isinstance(name, str):
        raise ValueError("log_stream_name is not a string")
    name = name.replace("{instance_id}", ident.instance_id).replace("{hostname}", ident.hostname)
    if "{local_hostname}" in name:
        name = name.replace("{local_hostname}", ident.meta("local-hostname") or "{local_hostname}")
    if "{ip_address}" in name:
        name = name.replace("{ip_address}", ident.meta("local-ipv4") or "{ip_address}")
    return name


def agent_glob(pattern, want_dirs=False):
    """Paths matching pattern like the agent's glob: `*` matches dotfiles,
    `**` matches any number of directories."""
    if not MAGIC_RE.search(pattern):
        ok = os.path.isdir(pattern) if want_dirs else os.path.isfile(pattern)
        return [pattern] if ok else []
    parts = pattern.split("/")
    paths = ["/" if pattern.startswith("/") else "."]
    for part in parts[1:] if pattern.startswith("/") else parts:
        new = []
        for base in paths:
            if part == "**":
                for root, dirs, _files in os.walk(base):
                    new.append(root)
            elif MAGIC_RE.search(part):
                try:
                    names = os.listdir(base)
                except OSError:
                    continue
                pat = part.replace("**", "*")
                new += [os.path.join(base, nm) for nm in names if fnmatch.fnmatchcase(nm, pat)]
            elif part:
                p = os.path.join(base, part)
                if os.path.lexists(p):
                    new.append(p)
            else:
                new.append(base)
        paths = new
    check = os.path.isdir if want_dirs else os.path.isfile
    return sorted({os.path.normpath(p) for p in paths if check(p)})


def rotated_for(pattern):
    """Rotated copies (x.1, x.2.gz, x-20261225) of files pattern matches or
    matched, whether or not the live file still exists."""
    d, base = os.path.split(pattern)
    dirs = agent_glob(d, want_dirs=True) if MAGIC_RE.search(d) else [d]
    base = base.replace("**", "*")
    out = []
    for dd in dirs:
        try:
            names = os.listdir(dd or ".")
        except OSError:
            continue
        for nm in names:
            m = ROTATED_RE.fullmatch(nm)
            if m and fnmatch.fnmatchcase(m.group(1), base):
                p = os.path.join(dd, nm)
                if os.path.isfile(p):
                    out.append(p)
    return sorted(out)


def open_lines(path, encoding="utf-8"):
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding=encoding, errors="replace", newline="\n")
    # split on \n only, like the agent; scan_lines strips a trailing \r
    return open(path, "r", encoding=encoding, errors="replace", newline="\n")


# ------------------------------------------------------------------ output

# Lines in print order; lines of the first group are never dropped.
ESSENTIAL = ("SUMMARY", "SHIPPED", "UNCHECKED", "ERROR", "SOURCE")
ORDER = ESSENTIAL + ("JOURNAL", "INFO", "SCANNED", "CANDIDATES", "CANDIDATE")


class Report:
    def __init__(self, matcher, out=None):
        self.matcher = matcher
        self.out = out or sys.stdout
        self.lines = []
        self.shipped_hits = 0
        self.journal_hits = 0
        self.unchecked = 0
        self.sources = 0

    def emit(self, *fields):
        self.lines.append("\t".join(self.matcher.redact(f) for f in fields))

    def unchecked_source(self, source, reason):
        self.unchecked += 1
        self.emit("UNCHECKED", source, reason)

    def shipped(self, counts, source):
        for i in sorted(counts):
            self.shipped_hits += counts[i]
            self.emit("SHIPPED", self.matcher.labels[i], source, str(counts[i]))

    def render(self, budget=OUTPUT_BUDGET):
        """Lines in ORDER, essential ones always, others while they fit, then END."""
        rank = {k: i for i, k in enumerate(ORDER)}
        ordered = sorted(self.lines, key=lambda ln: rank.get(ln.split("\t", 1)[0], len(ORDER)))
        out, size, omitted = [], 0, 0
        reserve = 40  # the END line
        for ln in ordered:
            essential = ln.split("\t", 1)[0] in ESSENTIAL
            if essential or size + len(ln) + 1 + reserve <= budget:
                out.append(ln)
                size += len(ln) + 1
            else:
                omitted += 1
        out.append(f"END\tlines={len(out)}\tomitted={omitted}")
        return "\n".join(out) + "\n"

    def flush(self):
        self.out.write(self.render())
        self.out.flush()


# -------------------------------------------------------------------- run

def yaml_candidates(text, file_label, extra_re=None):
    """[(label, value)] for secret string leaves of a YAML file (as for JSON)."""
    data = _load_yaml(text)
    return [] if data is None else json_candidates(data, file_label, extra_re)


# PEM armour lines are public framing, not secret: only the body is.
PEM_ARMOUR_RE = re.compile(r"-----(BEGIN|END) [A-Z0-9 ]+-----")


def text_candidates(text, file_label):
    """[(label, value)] for a plain-text secrets file: the whole file, less
    trailing CR/LF, is one value. A multi-line file gives one candidate per
    line, because lines are matched one at a time (a PEM key is findable
    only line by line). PEM BEGIN/END armour lines are skipped."""
    text = text.rstrip("\r\n")
    if "\n" not in text:
        return [(f"{file_label}:(file)", text)] if keep_value(text) else []
    out = []
    for n, line in enumerate(text.split("\n"), 1):
        line = line.strip()
        if keep_value(line) and not PEM_ARMOUR_RE.fullmatch(line):
            out.append((f"{file_label}:#{n}", line))
    return out


def is_text_secrets_file(path):
    """A *.txt file whose stem, with '-' as '_', is a secret key name."""
    stem, ext = os.path.splitext(os.path.basename(path))
    return ext == ".txt" and is_secret_key(stem.replace("-", "_"))


def load_candidates(args, problem, extra_re):
    """([(label, value)], files read). problem(path, reason) records a file
    that should have been read and was not."""
    candidates, files_read = [], 0
    files = []  # (path, format)
    for root, _dirs, names in os.walk(args.secrets_dir):
        files += [(os.path.join(root, f), "json") for f in names if f.endswith(".json")]
        files += [(os.path.join(root, f), "text") for f in names
                  if is_text_secrets_file(f)]
    if args.auto_files:
        files += [(p, fmt) for p, fmt in AUTO_FILES if os.path.isfile(p)]
    for fmt, patterns in (("json", args.extra_json), ("ini", args.extra_ini),
                          ("env", args.extra_env), ("yaml", args.extra_yaml),
                          ("text", args.extra_text)):
        for pattern in patterns:
            matches = glob.glob(pattern)
            if not matches:
                problem(pattern, "extra secrets file not found")
            files += [(m, fmt) for m in matches]
    parse = {"json": lambda text, path: json_candidates(json.loads(text), path, extra_re),
             "ini": lambda text, path: ini_candidates(text, path, extra_re),
             "env": lambda text, path: env_candidates(text, path, extra_re),
             "yaml": lambda text, path: yaml_candidates(text, path, extra_re),
             "text": lambda text, path: text_candidates(text, path)}
    for path, fmt in sorted(set(files)):
        if fmt == "yaml" and _load_yaml is None:
            problem(path, "secrets file unreadable: PyYAML not available")
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                candidates += parse[fmt](fh.read(), path)
        except Exception as e:  # noqa: BLE001 - message could quote file content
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


def scan_entry(entry, rep, ident):
    file_path = entry.get("file_path")
    if not isinstance(file_path, str) or not file_path:
        raise ValueError("file_path is not a string")
    group = entry.get("log_group_name") or file_path
    stream = stream_name(entry, ident)
    try:
        filters = compile_filters(entry)
    except ValueError as e:
        rep.unchecked_source(file_path, "filters not emulated: " + str(e))
        return
    if filters and entry.get("multi_line_start_pattern"):
        rep.unchecked_source(file_path, "filters with multi_line_start_pattern not emulated")
        return
    encoding = entry.get("encoding") or "utf-8"
    try:
        codecs.lookup(encoding)
    except (LookupError, TypeError):
        rep.unchecked_source(file_path, "encoding not supported here")
        return
    matched = agent_glob(file_path)
    rep.emit("SOURCE", "file", file_path, str(group), stream, str(len(matched)))
    # per entry: a file collected by two entries is shipped under both
    for p in sorted(set(matched) | set(rotated_for(file_path))):
        rep.sources += 1
        try:
            with open_lines(p, encoding) as fh:
                counts, total, kept = scan_lines(fh, rep.matcher, filters)
        except Exception as e:  # noqa: BLE001
            rep.unchecked_source(p, type(e).__name__)
            continue
        if counts:
            rep.emit("SCANNED", p, f"lines={total}", f"shipped_lines={kept}")
            rep.shipped(counts, p)


def scan_file_entries(entries, rep, ident):
    for entry in entries:
        try:
            scan_entry(entry, rep, ident)
        except Exception as e:  # noqa: BLE001
            fp = entry.get("file_path")
            rep.unchecked_source(fp if isinstance(fp, str) else "collect_list entry",
                                 "entry not checked: " + type(e).__name__)


def run_cmd_lines(cmd):
    """(lines iterator, finisher) for a command's merged stdout/stderr."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                            errors="replace")
    return proc.stdout, proc.wait


def list_containers(run=subprocess.run):
    """(inspect data of awslogs containers, [(source, reason)]); (None, [])
    when docker is not installed. Each container is inspected on its own, so
    one that disappears meanwhile is skipped rather than failing the rest."""
    kw = dict(capture_output=True, stdin=subprocess.DEVNULL, text=True)
    try:
        res = run(["docker", "ps", "-aq", "--no-trunc"], **kw)
    except FileNotFoundError:
        return None, []
    if res.returncode != 0:
        return [], [("docker", "docker ps failed")]
    containers, problems = [], []
    for cid in res.stdout.split():
        ins = run(["docker", "inspect", cid], **kw)
        if ins.returncode != 0:
            still = run(["docker", "ps", "-aq", "--no-trunc", "--filter", f"id={cid}"], **kw)
            if still.returncode == 0 and not still.stdout.strip():
                continue  # removed since it was listed: nothing left to ship
            problems.append(("docker:" + cid[:12], "docker inspect failed"))
            continue
        try:
            c = json.loads(ins.stdout)[0]
        except (ValueError, IndexError):
            problems.append(("docker:" + cid[:12], "docker inspect output unreadable"))
            continue
        log_cfg = (c.get("HostConfig") or {}).get("LogConfig") or {}
        if log_cfg.get("Type") == "awslogs":
            containers.append(c)
    return containers, problems


def render_tag(tag, c):
    """Docker's log tag template for a container; ValueError if unsupported."""
    cid = c.get("Id", "")
    image = c.get("Image", "")
    values = {"ID": cid[:12], "FullID": cid, "Name": c.get("Name", "").lstrip("/"),
              "ImageID": image.split(":", 1)[-1][:12], "ImageFullID": image,
              "ImageName": (c.get("Config") or {}).get("Image", ""), "DaemonName": "docker"}

    def sub(m):
        if m.group(1) not in values:
            raise ValueError("unsupported tag field")
        return values[m.group(1)]

    out = TAG_RE.sub(sub, tag)
    if "{{" in out:
        raise ValueError("unsupported tag template")
    return out


def awslogs_streams(c):
    """Stream names a container's awslogs driver writes to: awslogs-stream,
    else the rendered `tag`, else the full container ID. Docker documents
    awslogs-stream as overriding tag; when both are set both are reported."""
    opts = ((c.get("HostConfig") or {}).get("LogConfig") or {}).get("Config") or {}
    names = []
    if opts.get("awslogs-stream"):
        names.append(opts["awslogs-stream"])
    if opts.get("tag"):
        names.append(render_tag(opts["tag"], c))
    return names or [c.get("Id", "")]


def _size(text):
    m = re.fullmatch(r"(\d+)\s*([kmg]?)b?", str(text).strip().lower())
    if not m:
        raise ValueError("size")
    return int(m.group(1)) * {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[m.group(2)]


def cache_partial(c):
    """True when the container's dual-logging cache (what `docker logs` reads
    for awslogs containers) may have dropped its oldest lines: every rotation
    slot is in use (cache-max-file, default 5), or with one file it is near
    cache-max-size (default 20m)."""
    root = os.path.dirname(c.get("HostnamePath") or "")
    if not root:
        return False
    opts = ((c.get("HostConfig") or {}).get("LogConfig") or {}).get("Config") or {}
    max_file = int(opts.get("cache-max-file", 5))
    base = os.path.join(root, "container-cached.log")
    if max_file <= 1:
        try:
            return os.path.getsize(base) >= 0.9 * _size(opts.get("cache-max-size", "20m"))
        except OSError:
            return False
    last = f"{base}.{max_file - 1}"
    return os.path.exists(last) or os.path.exists(last + ".gz")


def scan_docker(rep, run=subprocess.run):
    try:
        containers, problems = list_containers(run)
    except Exception as e:  # noqa: BLE001
        rep.unchecked_source("docker", "could not list containers: " + type(e).__name__)
        return
    if containers is None:
        rep.emit("INFO", "docker not installed")
        return
    for source, reason in problems:
        rep.unchecked_source(source, reason)
    for c in containers:
        name = "docker:" + c.get("Name", "").lstrip("/")
        opts = ((c.get("HostConfig") or {}).get("LogConfig") or {}).get("Config") or {}
        group = opts.get("awslogs-group", "")
        rep.sources += 1
        try:
            streams = awslogs_streams(c)
        except ValueError as e:
            rep.unchecked_source(name, "awslogs tag not emulated: " + str(e))
            streams = []
        for s in streams:
            rep.emit("SOURCE", "docker", name[7:], group, s, "1")
        try:
            lines, wait = run_cmd_lines(["docker", "logs", c.get("Id", "")])
            counts, total, _ = scan_lines(lines, rep.matcher)
            rc = wait()
        except Exception as e:  # noqa: BLE001
            rep.unchecked_source(name, type(e).__name__)
            continue
        if counts:
            rep.emit("SCANNED", name, f"lines={total}", f"shipped_lines={total}")
        rep.shipped(counts, name)
        if rc != 0:
            # e.g. dual logging disabled: the shipped log cannot be read here
            rep.unchecked_source(name, f"docker logs exit {rc}")
            continue
        try:
            partial = cache_partial(c)
        except (ValueError, OSError):
            partial = True
        if partial:
            rep.unchecked_source(name, "local log cache is full; its oldest lines may be gone")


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
    return Identity(iid, socket.gethostname())


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--secrets-dir", default=SECRETS_DIR)
    p.add_argument("--extra-json", action="append", default=[],
                   help="extra JSON secrets file (glob); repeatable")
    p.add_argument("--extra-ini", action="append", default=[],
                   help="extra INI secrets file (glob); repeatable")
    p.add_argument("--extra-env", action="append", default=[],
                   help="extra KEY=VALUE (.env) secrets file (glob); repeatable")
    p.add_argument("--extra-yaml", action="append", default=[],
                   help="extra YAML secrets file (glob); repeatable")
    p.add_argument("--extra-text", action="append", default=[],
                   help="extra plain-text whole-file secrets file (glob); repeatable")
    p.add_argument("--no-auto-files", "--no-auto-ini", dest="auto_files", action="store_false",
                   help="do not read known secrets files (zulip-secrets.conf, /opt/onyx/.env, "
                        "Discourse app.yml); *.json and *.txt secrets under the secrets dir "
                        "are always read")
    p.add_argument("--key-regex", default=None,
                   help="extra regex for secret key names, OR-ed with the built-in one")
    p.add_argument("--agent-config", action="append", default=None,
                   help="CloudWatch agent JSON config; repeatable (default: the "
                        "agent's etc/amazon-cloudwatch-agent.json and .d/*.json)")
    p.add_argument("--no-journal", dest="journal", action="store_false")
    return p.parse_args(argv)


def _scan(args, rep, candidates):
    ident = instance_identity()
    configs = args.agent_config if args.agent_config is not None else agent_config_paths()
    if not configs:
        rep.unchecked_source(AGENT_CONFIG, "no CloudWatch agent config")
    scan_file_entries(load_agent_configs(configs, rep), rep, ident)
    scan_docker(rep)
    if args.journal:
        scan_journal(rep)
    if rep.sources == 0:
        rep.unchecked_source("shipped logs", "no shipped log file or awslogs container found")


def run(args, out=None):
    out = out or sys.stdout
    extra_re = re.compile(args.key_regex) if args.key_regex else None
    problems = []
    candidates, files_read = load_candidates(
        args, lambda path, reason: problems.append((path, reason)), extra_re)
    rep = Report(Matcher(needles_for(candidates)), out)
    try:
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
        aborted = False
        try:
            _scan(args, rep, candidates)
        except Exception as e:  # noqa: BLE001 - keep what was found; never print values
            rep.emit("ERROR", "check aborted: " + type(e).__name__)
            aborted = True
        if rep.shipped_hits:
            result, code = "LEAK", EXIT_LEAK
        elif rep.unchecked or aborted:
            result, code = "INCOMPLETE", EXIT_INCOMPLETE
        else:
            result, code = "CLEAN", EXIT_CLEAN
        rep.emit("SUMMARY", f"candidates={len(labels)}", f"sources={rep.sources}",
                 f"shipped_hits={rep.shipped_hits}", f"journal_hits={rep.journal_hits}",
                 f"unchecked={rep.unchecked}", f"result={result}")
        return code
    finally:
        rep.flush()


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
