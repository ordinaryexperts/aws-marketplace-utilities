"""Tests for the on-instance program log_leak_check_remote.py (no AWS, no root)."""
import gzip
import io
import json
import os
import re
import sys

import pytest

import log_leak_check_lib as lib
import log_leak_check_remote as r

DB_PW = "Db-Pass-1234567890"
SMTP_PW = "SmtpSecretValue/+=xyz"
ADMIN_PW = "AdminPw#2026!!"
AKID = "AKIAEXAMPLEEXAMPLE12"
VALUES = (DB_PW, SMTP_PW, ADMIN_PW)


# ----------------------------------------------------------------- key names

# Key names used by the pattern repos' user data and secrets files.
REAL_SECRET_KEYS = [
    "password", "DB_PASS", "DB_PASSWORD", "DB_READONLY_PASSWORD", "admin_password",
    "ADMIN_PASSWORD", "root_password", "email_password", "memcached_password",
    "postgres_password", "rabbitmq_password", "redis_password", "smtp_password", "SMTP_PASS",
    "pds_admin_password", "JIBRI_RECORDER_PASSWORD", "JIBRI_XMPP_PASSWORD",
    "JICOFO_AUTH_PASSWORD", "JIGASI_TRANSCRIBER_PASSWORD", "JIGASI_XMPP_PASSWORD",
    "JVB_AUTH_PASSWORD", "secret_access_key", "AWS_SECRET_ACCESS_KEY", "secret_key",
    "secret_key_base", "SECRET_KEY_BASE", "WEBUI_SECRET_KEY", "ENCRYPTION_KEY_SECRET",
    "USER_AUTH_SECRET", "SES_SECRET", "shared_secret", "otp_secret", "pds_jwt_secret",
    "pds_plc_rotation_key_k256_private_key_hex", "vapid_private_key", "app_key", "APP_KEY",
    "camo_key", "zulip_org_key", "s3_key", "SES_KEY", "avatar_salt",
    "active_record_encryption_deterministic_key", "active_record_encryption_primary_key",
    "active_record_encryption_key_derivation_salt",
    "AUTH_KEY", "SECURE_AUTH_KEY", "LOGGED_IN_KEY", "NONCE_KEY",
    "AUTH_SALT", "SECURE_AUTH_SALT", "LOGGED_IN_SALT", "NONCE_SALT",
    "token", "api_key", "app-key",
    # camelCase and short forms
    "encryptionKey", "signingKey", "clientSecret", "apiToken", "dbPwd", "pwd",
    "jwt", "JWT_SIGNING", "SENTRY_DSN", "dsn",
]
REAL_NOT_SECRET_KEYS = [
    "access_key_id", "ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID", "awsAccessKeyId", "username",
    "DB_USERNAME", "SMTP_USER", "SMTP_LOGIN", "host", "DB_HOST", "dbname", "port",
    "vapid_public_key", "VAPID_PUBLIC_KEY", "publicKey", "zulip_org_id", "ZULIP_ORG_ID",
    "DB_SECRET_ARN", "SECRET_NAME", "secretArn", "INSTANCE_ID", "AUTH_TYPE",
    "SESSION_EXPIRE_TIME_SECONDS", "keyboard", "monkey", "OPENSEARCH_AUTH_METHOD",
]


@pytest.mark.parametrize("key", REAL_SECRET_KEYS)
def test_secret_keys(key):
    assert r.is_secret_key(key)


@pytest.mark.parametrize("key", REAL_NOT_SECRET_KEYS)
def test_not_secret_keys(key):
    assert not r.is_secret_key(key)


def test_access_key_id_values_are_never_candidates():
    # Zulip's s3_key holds the access key ID: a secret-looking name, not a secret
    data = {"s3_key": AKID, "SES_KEY": "ASIAEXAMPLEEXAMPLE34", "s3_secret_key": DB_PW}
    assert r.json_candidates(data, "f") == [("f:s3_secret_key", DB_PW)]
    ini = f"[secrets]\ns3_key = {AKID}\ns3_secret_key = {DB_PW}\n"
    assert r.ini_candidates(ini, "z") == [("z:[secrets].s3_secret_key", DB_PW)]


# ----------------------------------------------------------------- candidates

def test_json_candidates_labels_and_filters():
    data = {
        "username": "dbadminuser",
        "password": DB_PW,
        "access_key_id": AKID,
        "smtp_password": SMTP_PW,
        "short_token": "1234567",      # 7 chars: below the floor
        "eight_token": "12345678",     # exactly 8: kept
        "port": 5432,
        "nested": {"admin": {"password": ADMIN_PW}},
        "list": [{"api_key": "abcdefghij"}],
    }
    got = dict(r.json_candidates(data, "/opt/oe/patterns/x.json"))
    # keys that are not secret names are shown by position, never by name
    assert got == {
        "/opt/oe/patterns/x.json:password": DB_PW,
        "/opt/oe/patterns/x.json:smtp_password": SMTP_PW,
        "/opt/oe/patterns/x.json:eight_token": "12345678",
        "/opt/oe/patterns/x.json:#7.#0.password": ADMIN_PW,
        "/opt/oe/patterns/x.json:#8[0].api_key": "abcdefghij",
    }


def test_json_candidates_inherit_secret_parent():
    data = {"secrets": {"db": DB_PW, "id": "12345678-uuid", "smtp": {"x": SMTP_PW}},
            "credentials": ["listed-secret-1"], "other": {"db": "not-a-secret-1"}}
    got = dict(r.json_candidates(data, "f"))
    assert got == {"f:secrets.#0": DB_PW, "f:secrets.#2.#0": SMTP_PW,
                   "f:credentials[0]": "listed-secret-1"}


def test_json_labels_never_print_unknown_keys():
    token_key = "tok_9f8e7d6c5b4a"
    got = r.json_candidates({"tokens": {token_key: "value-of-the-token"}}, "f")
    assert got == [("f:tokens.#0", "value-of-the-token")]
    assert token_key not in got[0][0]


def test_json_candidates_extra_key_regex():
    data = {"username": "someuser1", "license": "LIC-123456789"}
    assert r.json_candidates(data, "f") == []
    got = r.json_candidates(data, "f", re.compile("(?i)license"))
    assert got == [("f:license", "LIC-123456789")]


def test_ini_candidates():
    text = ("[secrets]\nrabbitmq_password = rabbitpw12345\n"
            "zulip_org_id = 1111-2222-3333\ncamo_key = camokey123456\nshort_secret = abc\n"
            "[database]\nhost = db.example.internal\n")
    got = dict(r.ini_candidates(text, "/etc/zulip/zulip-secrets.conf"))
    assert got == {
        "/etc/zulip/zulip-secrets.conf:[secrets].rabbitmq_password": "rabbitpw12345",
        "/etc/zulip/zulip-secrets.conf:[secrets].camo_key": "camokey123456",
    }


def test_env_candidates():
    text = "\n".join([
        "# comment POSTGRES_PASSWORD=commented-out-1",
        "",
        "AWS_REGION=us-east-1",
        "export POSTGRES_PASSWORD=plain-value-123",
        "USER_AUTH_SECRET='single quoted # not a comment'",
        'ENCRYPTION_KEY_SECRET="double \\"quoted\\" value"',
        "DB_READONLY_PASSWORD=unquoted-value-9 # trailing comment",
        "  SMTP_PASS = spaced-value-77  ",
        "AWS_ACCESS_KEY_ID=" + AKID,
        "SES_KEY=" + AKID,
        "NOT_AN_ASSIGNMENT",
        "REDIS_PASSWORD=",
    ])
    got = dict(r.env_candidates(text, "/opt/onyx/.env"))
    assert got == {
        "/opt/onyx/.env:POSTGRES_PASSWORD": "plain-value-123",
        "/opt/onyx/.env:USER_AUTH_SECRET": "single quoted # not a comment",
        "/opt/onyx/.env:ENCRYPTION_KEY_SECRET": 'double "quoted" value',
        "/opt/onyx/.env:DB_READONLY_PASSWORD": "unquoted-value-9",
        "/opt/onyx/.env:SMTP_PASS": "spaced-value-77",
    }


def test_needles_variants_and_dedup():
    needles = r.needles_for([("a:password", SMTP_PW), ("b:smtp_password", SMTP_PW),
                             ("c:password", DB_PW)])
    by_needle = {n: lab for lab, n in needles}
    assert by_needle[SMTP_PW] == "a:password,b:smtp_password"
    assert by_needle["SmtpSecretValue%2F%2B%3Dxyz"].startswith("a:password [urlencoded]")
    assert by_needle["SmtpSecretValue%2f%2b%3dxyz"].startswith("a:password [urlencoded-lower]")
    assert by_needle["SmtpSecretValue\\/+=xyz"].startswith("a:password [php-json]")
    assert by_needle[DB_PW] == "c:password"


def test_needles_go_json_and_form_encoding():
    value = "a<b>&c d-12345"
    needles = {n for _, n in r.needles_for([("k:password", value)])}
    assert "a\\u003cb\\u003e\\u0026c d-12345" in needles
    assert "a%3Cb%3E%26c+d-12345" in needles
    assert "a%3Cb%3E%26c%20d-12345" in needles


def test_needles_multiline_value():
    pem = "-----BEGIN KEY-----\nAAAABBBBCCCCDDDD\nshort\nEEEEFFFFGGGGHHHH\n-----END KEY-----"
    needles = dict(r.needles_for([("k:private_key", pem)]))
    assert needles == {"k:private_key[line 1]": "AAAABBBBCCCCDDDD",
                       "k:private_key[line 2]": "EEEEFFFFGGGGHHHH"}


# ------------------------------------------------------------------ filters

def _matcher(*values):
    return r.Matcher(r.needles_for([(f"f:k{i}", v) for i, v in enumerate(values)]))


def test_exclude_filter_drops_matching_lines():
    m = _matcher(ADMIN_PW)
    lines = [f"User password: {ADMIN_PW}", f"other {ADMIN_PW}", "plain"]
    filters = r.compile_filters({"filters": [{"type": "exclude", "expression": "User password:"}]})
    counts, total, kept = r.scan_lines(lines, m, filters)
    assert (counts, total, kept) == ({0: 1}, 3, 2)


def test_include_filter_keeps_only_matching_lines():
    m = _matcher(ADMIN_PW)
    lines = [f"ERROR {ADMIN_PW}", f"DEBUG {ADMIN_PW}", "ERROR x"]
    filters = r.compile_filters({"filters": [{"type": "include", "expression": "^ERROR"}]})
    counts, total, kept = r.scan_lines(lines, m, filters)
    assert (counts, total, kept) == ({0: 1}, 3, 2)


def test_line_endings_are_stripped_before_filtering():
    m = _matcher(ADMIN_PW)
    filters = r.compile_filters({"filters": [{"type": "include", "expression": r"END\z"}]})
    counts, total, kept = r.scan_lines([f"pw {ADMIN_PW} END\r\n", "x END\n"], m, filters)
    assert (counts, total, kept) == ({0: 1}, 2, 2)
    filters = r.compile_filters({"filters": [{"type": "include", "expression": "END$"}]})
    assert r.scan_lines([f"pw {ADMIN_PW} END\r\n"], m, filters)[0] == {0: 1}


def test_filters_are_anded_in_order():
    filters = r.compile_filters({"filters": [
        {"type": "include", "expression": "app"},
        {"type": "exclude", "expression": "health"},
    ]})
    assert r.passes_filters("app request", filters)
    assert not r.passes_filters("app health", filters)
    assert not r.passes_filters("other", filters)


def test_bad_filter_type_raises():
    with pytest.raises(ValueError):
        r.compile_filters({"filters": [{"type": "drop", "expression": "x"}]})


@pytest.mark.parametrize("expr", [
    "(?U)a+b",            # Go: ungreedy; Python: Unicode
    "(?x)a b",            # verbose: not in RE2
    "(?a)x", "(?L)x",
    r"\pL+", r"\p{Greek}", r"\PL",
    "[[:alpha:]]+",       # POSIX class: Go class, Python literal set
    "(?=x)y", "(?!x)y", "(?<=x)y", "(?<!x)y",
    r"(\w)\1",            # backreference
    "(?>ab)",             # atomic group
    "a++", "a*+", "a?+",  # possessive
    "a{,3}",              # Python {0,3}; Go literal
    r"\Qa.b\E",
    r"end\Z",             # Python only; Go uses \z
])
def test_regex_outside_the_shared_subset_is_rejected(expr):
    with pytest.raises(ValueError):
        r.compile_filters({"filters": [{"type": "exclude", "expression": expr}]})


@pytest.mark.parametrize("expr,line,matches", [
    ("(?i)user password:", "USER PASSWORD: x", True),
    (r"^\d+ ERROR\b", "12 ERROR x", True),
    (r"^\d", "٣ Arabic-Indic digit", False),      # RE2 \d is ASCII-only
    (r"\w+@", "é@", False),                        # RE2 \w is ASCII-only
    ("(?s:a.b)", "a-b", True),
    ("[^]x]y", "zy", True),
    (r"(?P<n>ab)c", "abc", True),
    (r"a\\Z", "a\\Z", True),                           # escaped backslash, not \Z
    (r"end\z", "the end", True),
])
def test_shared_subset_matches_like_re2(expr, line, matches):
    filters = r.compile_filters({"filters": [{"type": "include", "expression": expr}]})
    assert r.passes_filters(line, filters) is matches


def test_url_encoded_form_is_counted():
    m = _matcher(SMTP_PW)
    counts, _, _ = r.scan_lines(["smtp://u:SmtpSecretValue%2F%2B%3Dxyz@host"], m)
    assert sum(counts.values()) == 1


def test_redact():
    m = _matcher(DB_PW)
    assert m.redact(f"path/{DB_PW}/x") == "path/[redacted]/x"
    assert r.Matcher([]).redact("x") == "x"


# ------------------------------------------------------------ agent config

def test_collect_entries_take_logs_level_stream_default():
    cfg = {"logs": {"log_stream_name": "{hostname}-default", "logs_collected": {"files": {
        "collect_list": [{"file_path": "/a"}, {"file_path": "/b", "log_stream_name": "own"}]}}}}
    entries = r.collect_entries(cfg)
    assert [e["log_stream_name"] for e in entries] == ["{hostname}-default", "own"]
    no_default = r.collect_entries({"logs": {"logs_collected": {"files": {
        "collect_list": [{"file_path": "/a"}]}}}})
    assert no_default[0]["log_stream_name"] == "{instance_id}"


def test_stream_name_placeholders(monkeypatch):
    calls = []

    def imds(path):
        calls.append(path)
        return {"local-hostname": "ip-10-0-0-5.ec2.internal", "local-ipv4": "10.0.0.5"}[path]

    ident = r.Identity("i-1", "myhost", imds=imds)
    assert r.stream_name({"log_stream_name": "{instance_id}-/var/log/syslog"}, ident) == \
        "i-1-/var/log/syslog"
    assert calls == []  # IMDS only when a placeholder needs it
    name = "{hostname}|{local_hostname}|{ip_address}"
    assert r.stream_name({"log_stream_name": name}, ident) == \
        "myhost|ip-10-0-0-5.ec2.internal|10.0.0.5"


def test_agent_glob_matches_dotfiles_and_double_star(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    for p in (".hidden.log", "app.log", "a/one.log", "a/b/two.log", "a/b/.dot.log", "x.txt"):
        (tmp_path / p).write_text("x\n")
    got = r.agent_glob(str(tmp_path / "*.log"))
    assert got == [str(tmp_path / ".hidden.log"), str(tmp_path / "app.log")]
    deep = r.agent_glob(str(tmp_path / "**" / "*.log"))
    assert set(deep) == {str(tmp_path / p) for p in (
        ".hidden.log", "app.log", "a/one.log", "a/b/two.log", "a/b/.dot.log")}
    assert r.agent_glob(str(tmp_path / "app.log")) == [str(tmp_path / "app.log")]
    assert r.agent_glob(str(tmp_path / "missing.log")) == []


def test_rotated_copies_even_when_live_file_is_missing(tmp_path):
    for n in ("syslog.1", "syslog.2.gz", "syslog-20261225", "syslog.bak", "syslogx.1",
              "app.log.1", "other.txt.1"):
        (tmp_path / n).write_text("x\n")
    assert r.rotated_for(str(tmp_path / "syslog")) == [
        str(tmp_path / n) for n in ("syslog-20261225", "syslog.1", "syslog.2.gz")]
    assert r.rotated_for(str(tmp_path / "*.log")) == [str(tmp_path / "app.log.1")]


# -------------------------------------------------------------------- docker

class Res:
    def __init__(self, out="", rc=0):
        self.stdout = out
        self.returncode = rc


def _container(name, cid, opts, log_type="awslogs", root=None):
    c = {"Name": "/" + name, "Id": cid, "Image": "sha256:" + "ab" * 32,
         "Config": {"Image": "onyxdotapp/onyx-backend:v1"},
         "HostConfig": {"LogConfig": {"Type": log_type, "Config": opts}}}
    if root:
        c["HostnamePath"] = os.path.join(root, "hostname")
    return c


def test_awslogs_streams_from_stream_tag_or_id():
    cid = "c" * 64
    assert r.awslogs_streams(_container("web", cid, {"awslogs-stream": "s1"})) == ["s1"]
    assert r.awslogs_streams(_container("api_server", cid,
                                        {"tag": "i-0abc-{{.Name}}"})) == ["i-0abc-api_server"]
    tag = "{{.ID}}/{{.FullID}}/{{ .ImageName }}/{{.ImageID}}/{{.DaemonName}}"
    assert r.awslogs_streams(_container("x", cid, {"tag": tag})) == [
        f"{'c' * 12}/{cid}/onyxdotapp/onyx-backend:v1/{'ab' * 6}/docker"]
    # both set: Docker documents awslogs-stream as winning; report both names
    assert r.awslogs_streams(_container("w", cid, {"awslogs-stream": "s1", "tag": "{{.Name}}"})) \
        == ["s1", "w"]
    assert r.awslogs_streams(_container("x", cid, {})) == [cid]
    with pytest.raises(ValueError):
        r.awslogs_streams(_container("x", cid, {"tag": "{{.Unknown}}"}))


def test_list_containers_inspects_one_at_a_time():
    ids = ["a" * 64, "b" * 64, "c" * 64, "d" * 64]
    good = {ids[0]: _container("web", ids[0], {}),
            ids[1]: _container("db", ids[1], {}, log_type="json-file")}

    def run(cmd, **kw):
        if cmd[:2] == ["docker", "ps"] and "--filter" not in cmd:
            return Res("\n".join(ids) + "\n")
        if cmd[:2] == ["docker", "ps"]:  # does it still exist?
            gone = cmd[-1] == f"id={ids[2]}"
            return Res("" if gone else ids[3] + "\n")
        if cmd[:2] == ["docker", "inspect"]:
            if cmd[2] in good:
                return Res(json.dumps([good[cmd[2]]]))
            return Res("", 1)
        raise AssertionError(cmd)

    containers, problems = r.list_containers(run)
    assert [c["Id"] for c in containers] == [ids[0]]          # awslogs only
    assert problems == [("docker:" + "d" * 12, "docker inspect failed")]


def test_list_containers_without_docker():
    def missing(cmd, **kw):
        raise FileNotFoundError

    assert r.list_containers(missing) == (None, [])


def test_cache_partial(tmp_path):
    root = str(tmp_path)
    c = _container("web", "a" * 64, {}, root=root)
    assert not r.cache_partial(c)
    (tmp_path / "container-cached.log").write_text("x")
    (tmp_path / "container-cached.log.3.gz").write_text("x")
    assert not r.cache_partial(c)
    (tmp_path / "container-cached.log.4.gz").write_text("x")   # default cache-max-file 5
    assert r.cache_partial(c)
    c2 = _container("web", "a" * 64, {"cache-max-file": "10"}, root=root)
    assert not r.cache_partial(c2)
    c3 = _container("web", "a" * 64, {"cache-max-file": "1", "cache-max-size": "10"},
                    root=root)
    (tmp_path / "container-cached.log").write_text("x" * 9)
    assert r.cache_partial(c3)


# -------------------------------------------------------------- end to end

@pytest.fixture
def instance(tmp_path, monkeypatch):
    """A fake instance: secrets dir, agent config and shipped log files."""
    sec = tmp_path / "opt-oe-patterns"
    (sec / "sub").mkdir(parents=True)
    (sec / "db-secret.json").write_text(json.dumps({"username": "dbadmin1", "password": DB_PW}))
    (sec / "sub" / "instance.json").write_text(json.dumps(
        {"access_key_id": AKID, "smtp_password": SMTP_PW, "admin_password": ADMIN_PW}))
    (sec / "secret-arn.txt").write_text("arn:aws:secretsmanager:...")
    logs = tmp_path / "log"
    logs.mkdir()
    (logs / "cloud-init-output.log").write_text(f"boot\nusing key {AKID}\n")
    (logs / "app.log").write_text(f"User password: {ADMIN_PW}\nok\n")
    entries = [
        {"file_path": str(logs / "cloud-init-output.log"), "log_group_name": "sys",
         "log_stream_name": "{instance_id}-/var/log/cloud-init-output.log"},
        {"file_path": str(logs / "*.log"), "log_group_name": "app",
         "filters": [{"type": "exclude", "expression": "User password:"}]},
    ]
    cfg_path = tmp_path / "agent.json"

    def write_cfg(extra=()):
        cfg_path.write_text(json.dumps({"logs": {"logs_collected": {"files": {
            "collect_list": entries + list(extra)}}}}))

    write_cfg()
    monkeypatch.setattr(r, "list_containers", lambda run=None: (None, []))
    monkeypatch.setattr(r, "AUTO_FILES", ())
    monkeypatch.setattr(r, "instance_identity", lambda: r.Identity("i-0abc", "host"))

    def go(*extra):
        out = io.StringIO()
        args = r.parse_args(["--secrets-dir", str(sec), "--agent-config", str(cfg_path),
                             "--no-journal", *extra])
        code = r.run(args, out)
        return code, out.getvalue()

    go.logs = logs
    go.sec = sec
    go.cfg = cfg_path
    go.write_cfg = write_cfg
    return go


def _assert_no_values(text):
    for v in VALUES:
        assert v not in text
    assert "SmtpSecretValue%2F" not in text


def test_clean_instance(instance):
    code, out = instance()
    _assert_no_values(out)
    assert code == 0, out
    assert "result=CLEAN" in out
    assert "CANDIDATES\t3\tfiles=2" in out
    assert "access_key_id" not in out
    assert "SOURCE\tfile\t" in out and "sys\ti-0abc-/var/log/cloud-init-output.log" in out
    assert "SCANNED" not in out          # clean files are not listed
    assert out.rstrip().splitlines()[-1].startswith("END\t")


def test_leak_in_shipped_file(instance):
    with open(instance.logs / "cloud-init-output.log", "a") as fh:
        fh.write(f"+ docker run -e PASSWORD={DB_PW} -e SMTP={SMTP_PW}\n")
    code, out = instance()
    _assert_no_values(out)
    assert code == 1
    assert re.search(r"SHIPPED\t\S*db-secret.json:password\t\S*cloud-init-output.log\t1", out)
    assert re.search(r"SHIPPED\t\S*smtp_password\t\S*cloud-init-output.log\t1", out)
    assert re.search(r"SCANNED\t\S*cloud-init-output.log\tlines=3", out)
    assert "result=LEAK" in out
    # the decision lines come first, so SSM's 24,000-character cut cannot drop them
    first = [ln.split("\t")[0] for ln in out.splitlines()][:4]
    assert first[0] == "SUMMARY" and set(first[1:]) == {"SHIPPED"}


def test_leak_in_rotated_gzip(instance):
    with gzip.open(instance.logs / "app.log.2.gz", "wt") as fh:
        fh.write(f"old line {ADMIN_PW}\n")
    code, out = instance()
    _assert_no_values(out)
    assert code == 1
    assert re.search(r"SHIPPED\t\S*admin_password\t\S*app.log.2.gz\t1", out)


def test_entry_encoding_is_honoured(instance):
    (instance.logs / "wide.txt").write_bytes(f"x {ADMIN_PW}\n".encode("utf-16"))
    instance.write_cfg([{"file_path": str(instance.logs / "wide.txt"), "log_group_name": "app",
                         "encoding": "utf-16"}])
    code, out = instance()
    assert code == 1
    assert re.search(r"SHIPPED\t\S*admin_password\t\S*wide.txt\t1", out)


def test_unknown_encoding_is_unchecked(instance):
    instance.write_cfg([{"file_path": str(instance.logs / "app.log"), "encoding": "klingon"}])
    code, out = instance()
    assert code == 2
    assert "UNCHECKED" in out and "encoding" in out


def test_filters_with_multiline_pattern_are_unchecked(instance):
    # include ERROR on a two-line event: the value on line 2 ships with the event
    (instance.logs / "multi.txt").write_text(f"ERROR start\n  {ADMIN_PW}\n")
    instance.write_cfg([{"file_path": str(instance.logs / "multi.txt"), "log_group_name": "app",
                         "multi_line_start_pattern": "{timestamp_format}",
                         "filters": [{"type": "include", "expression": "ERROR"}]}])
    code, out = instance()
    _assert_no_values(out)
    assert code == 2
    assert re.search(r"UNCHECKED\t\S*multi.txt\t.*multi_line_start_pattern", out)


def test_multiline_pattern_without_filters_is_scanned(instance):
    (instance.logs / "multi.txt").write_text(f"[t] start\n  {ADMIN_PW}\n")
    instance.write_cfg([{"file_path": str(instance.logs / "multi.txt"), "log_group_name": "app",
                         "multi_line_start_pattern": r"^\["}])
    code, out = instance()
    assert code == 1


def test_bad_entry_types_are_unchecked_not_fatal(instance):
    instance.write_cfg([{"file_path": 42}, {"file_path": str(instance.logs / "app.log"),
                                            "log_stream_name": ["not", "a", "string"]}])
    code, out = instance()
    assert code == 2
    assert out.count("UNCHECKED") == 2
    assert "result=INCOMPLETE" in out


def test_unreadable_secrets_file_is_incomplete(instance):
    (instance.sec / "broken.json").write_text("{not json " + DB_PW)
    code, out = instance()
    _assert_no_values(out)
    assert code == 2
    assert "UNCHECKED" in out and "secrets file unreadable: JSONDecodeError" in out


def test_no_candidates_is_incomplete(tmp_path, monkeypatch):
    monkeypatch.setattr(r, "AUTO_FILES", ())
    out = io.StringIO()
    code = r.run(r.parse_args(["--secrets-dir", str(tmp_path), "--agent-config",
                               str(tmp_path / "none.json"), "--no-journal"]), out)
    assert code == 2
    assert "candidates=0" in out.getvalue()


def test_missing_extra_file_is_incomplete(instance):
    code, out = instance("--extra-ini", "/nonexistent/zulip-secrets.conf")
    assert code == 2
    assert "extra secrets file not found" in out


def test_extra_ini(instance, tmp_path):
    ini = tmp_path / "zulip-secrets.conf"
    ini.write_text("[secrets]\npostgres_password = PgPass99999\n")
    with open(instance.logs / "app.log", "a") as fh:
        fh.write("connecting with PgPass99999\n")
    code, out = instance("--extra-ini", str(ini))
    assert code == 1
    assert "PgPass99999" not in out
    assert "[secrets].postgres_password" in out


def test_extra_env(instance, tmp_path):
    env = tmp_path / ".env"
    env.write_text("POSTGRES_PASSWORD='OnyxPg-123456'\nAUTH_TYPE=basic\n")
    with open(instance.logs / "app.log", "a") as fh:
        fh.write("dsn postgres://u:OnyxPg-123456@db\n")
    code, out = instance("--extra-env", str(env))
    assert code == 1
    assert "OnyxPg-123456" not in out
    assert ".env:POSTGRES_PASSWORD" in out


DISCOURSE_APP_YML = """\
templates:
  - "templates/web.template.yml"
params:
  version: v2026.7.8
env:
  LANG: en_US.UTF-8
  DISCOURSE_DB_USERNAME: "discourse"
  DISCOURSE_DB_PASSWORD: "Dc-DbPass-123456"
  DISCOURSE_S3_ACCESS_KEY_ID: "%s"
  DISCOURSE_S3_SECRET_ACCESS_KEY: 'Dc/S3+Secret=abcdef'
  DISCOURSE_SMTP_PORT: 587
  DISCOURSE_SMTP_PASSWORD: Dc-SmtpPass-7890
  # DISCOURSE_MAXMIND_LICENSE_KEY: commented-out-1
  DISCOURSE_REDIS_PASSWORD: short
hooks:
  after_code:
    - exec:
        cd: $home/plugins
        cmd:
          - git clone https://github.com/discourse/docker_manager.git
""" % AKID


def test_yaml_candidates():
    got = dict(r.yaml_candidates(DISCOURSE_APP_YML, "/var/discourse/containers/app.yml"))
    assert got == {
        "/var/discourse/containers/app.yml:#2.DISCOURSE_DB_PASSWORD": "Dc-DbPass-123456",
        "/var/discourse/containers/app.yml:#2.DISCOURSE_S3_SECRET_ACCESS_KEY":
            "Dc/S3+Secret=abcdef",
        "/var/discourse/containers/app.yml:#2.DISCOURSE_SMTP_PASSWORD": "Dc-SmtpPass-7890",
    }


def test_yaml_candidates_empty_document():
    assert r.yaml_candidates("", "/x.yml") == []


def test_discourse_app_yml_is_an_auto_file():
    assert ("/var/discourse/containers/app.yml", "yaml") in r.AUTO_FILES


def test_extra_yaml(instance, tmp_path):
    app = tmp_path / "app.yml"
    app.write_text(DISCOURSE_APP_YML)
    with open(instance.logs / "app.log", "a") as fh:
        fh.write("smtp auth Dc-SmtpPass-7890 rejected\n")
    code, out = instance("--extra-yaml", str(app))
    assert code == 1
    assert "Dc-SmtpPass-7890" not in out
    assert "app.yml:#2.DISCOURSE_SMTP_PASSWORD" in out


def test_yaml_without_pyyaml_is_unchecked(instance, tmp_path, monkeypatch):
    app = tmp_path / "app.yml"
    app.write_text(DISCOURSE_APP_YML)
    monkeypatch.setattr(r, "_load_yaml", None)
    code, out = instance("--extra-yaml", str(app))
    assert code == 2
    assert "UNCHECKED" in out and "PyYAML not available" in out


SALT = "Zk3-hash-salt_0123456789abcdef"


def test_text_candidates_single_line():
    assert r.text_candidates(SALT, "/opt/oe/patterns/drupal/salt.txt") == [
        ("/opt/oe/patterns/drupal/salt.txt:(file)", SALT)]


def test_text_candidates_trailing_newline_is_removed():
    assert r.text_candidates(SALT + "\n", "f") == [("f:(file)", SALT)]
    assert r.text_candidates(SALT + "\r\n", "f") == [("f:(file)", SALT)]


def test_text_candidates_multi_line_is_matched_line_by_line():
    pem = "-----BEGIN KEY-----\r\nAbCdEfGhIjKlMnOp\r\n  QrStUvWxYz012345  \r\nshort\r\n"
    assert r.text_candidates(pem, "k.txt") == [
        ("k.txt:#2", "AbCdEfGhIjKlMnOp"),
        ("k.txt:#3", "QrStUvWxYz012345"),
    ]


def test_text_candidates_pem_armour_lines_are_not_candidates():
    pem = ("-----BEGIN RSA PRIVATE KEY-----\nAbCdEfGhIjKlMnOp\nQrStUvWxYz012345\n"
           "-----END RSA PRIVATE KEY-----\n")
    assert r.text_candidates(pem, "k.pem.txt") == [
        ("k.pem.txt:#2", "AbCdEfGhIjKlMnOp"),
        ("k.pem.txt:#3", "QrStUvWxYz012345"),
    ]


def test_text_candidates_short_value_is_dropped():
    assert r.text_candidates("1234567", "f") == []
    assert r.text_candidates("1234567\n", "f") == []
    assert r.text_candidates("", "f") == []


def test_text_candidates_access_key_id_is_dropped():
    assert r.text_candidates(AKID, "f") == []
    assert r.text_candidates(f"{AKID}\n{SALT}\n", "f") == [("f:#2", SALT)]


def test_text_file_discovery_by_stem():
    for name in ("salt.txt", "hash-salt.txt", "admin_password.txt", "jwt-secret.txt"):
        assert r.is_text_secrets_file(f"/s/{name}"), name
    for name in ("hostname.txt", "cloudfront.txt", "secret-arn.txt", "secret-name.txt",
                 "db-secret-arn.txt", "rabbitmq-secret-name.txt", "instance-secret-arn.txt",
                 "salt.json", "salt"):
        assert not r.is_text_secrets_file(f"/s/{name}"), name


def test_salt_txt_is_found_automatically(instance):
    sub = instance.sec / "drupal"
    sub.mkdir()
    (sub / "salt.txt").write_text(SALT)                 # no newline, as jq -j writes it
    (instance.sec / "hostname.txt").write_text("host-name-1234567")
    with open(instance.logs / "app.log", "a") as fh:
        fh.write(f"hash_salt={SALT} host-name-1234567\n")
    code, out = instance()
    assert code == 1
    assert SALT not in out
    assert re.search(r"SHIPPED\t\S*drupal/salt.txt:\(file\)\t\S*app.log\t1", out)
    assert "hostname.txt" not in out


def test_pem_begin_line_in_a_log_is_not_a_leak(instance):
    (instance.sec / "private-key.txt").write_text(
        "-----BEGIN PRIVATE KEY-----\nAbCdEfGhIjKlMnOpQrSt\n-----END PRIVATE KEY-----\n")
    with open(instance.logs / "app.log", "a") as fh:
        fh.write("loading -----BEGIN PRIVATE KEY----- from disk\n")
    code, out = instance()
    assert code == 0
    assert "SHIPPED" not in out and "result=CLEAN" in out
    with open(instance.logs / "app.log", "a") as fh:
        fh.write("body AbCdEfGhIjKlMnOpQrSt\n")
    code, out = instance()
    assert code == 1 and "private-key.txt:#2" in out and "AbCdEfGhIjKlMnOpQrSt" not in out


def test_salt_txt_not_in_logs_is_clean(instance):
    (instance.sec / "salt.txt").write_text(SALT)
    code, out = instance()
    assert code == 0 and SALT not in out


def test_non_secret_text_files_are_not_candidates(instance):
    (instance.sec / "secret-name.txt").write_text("a-secret-name-12345")
    with open(instance.logs / "app.log", "a") as fh:
        fh.write("a-secret-name-12345\n")
    code, out = instance()
    assert code == 0
    assert "secret-name.txt" not in out


def test_extra_text(instance, tmp_path):
    key = tmp_path / "token.dat"
    key.write_text("Tok-Value-9876543210\n")
    with open(instance.logs / "app.log", "a") as fh:
        fh.write("auth Tok-Value-9876543210 failed\n")
    code, out = instance("--extra-text", str(key))
    assert code == 1
    assert "Tok-Value-9876543210" not in out
    assert "token.dat:(file)" in out


def test_extra_text_missing_glob_is_incomplete(instance):
    code, out = instance("--extra-text", "/nonexistent/salt.txt")
    assert code == 2
    assert "extra secrets file not found" in out


def test_main_never_prints_exception_messages(monkeypatch, capsys):
    def boom(args, out=None):
        raise RuntimeError(f"value was {DB_PW}")
    monkeypatch.setattr(r, "run", boom)
    assert r.main(["--no-journal"]) == 2
    captured = capsys.readouterr()
    assert DB_PW not in captured.out + captured.err
    assert "ERROR\tcheck aborted: RuntimeError" in captured.out


def test_failure_after_scanning_keeps_findings(instance, monkeypatch):
    with open(instance.logs / "cloud-init-output.log", "a") as fh:
        fh.write(f"leak {DB_PW}\n")

    def boom(rep, run=None):
        raise RuntimeError(f"docker said {DB_PW}")
    monkeypatch.setattr(r, "scan_docker", boom)
    code, out = instance()
    _assert_no_values(out)
    assert code == 1                       # the leak found before the failure still counts
    assert "SHIPPED\t" in out and "ERROR\tcheck aborted: RuntimeError" in out


def test_output_is_ordered_and_trimmed_to_budget(instance, monkeypatch):
    # many candidates and sources: CANDIDATE lines are dropped first, never decisions
    data = {f"token_{i:04d}": f"value-number-{i:06d}" for i in range(1500)}
    (instance.sec / "many.json").write_text(json.dumps(data))
    with open(instance.logs / "cloud-init-output.log", "a") as fh:
        fh.write(f"leak {DB_PW}\n")
    code, out = instance()
    assert code == 1
    assert len(out) <= r.OUTPUT_BUDGET
    lines = out.splitlines()
    assert lines[0].startswith("SUMMARY\t")
    assert any(ln.startswith("SHIPPED\t") for ln in lines)
    assert sum(ln.startswith("SOURCE\t") for ln in lines) == 2
    end = lines[-1].split("\t")
    assert end[0] == "END" and int(end[2].split("=")[1]) > 0   # omitted=N


def test_docker_and_journal(instance, monkeypatch):
    c = _container("web", "c" * 64, {"awslogs-group": "app", "awslogs-stream": "i-0abc-web"})
    monkeypatch.setattr(r, "list_containers", lambda run=None: ([c], []))
    monkeypatch.setattr(r, "cache_partial", lambda c: False)
    outputs = {
        ("docker", "logs", "c" * 64): [f"login ok token {SMTP_PW}\r\n"],
        ("journalctl",): [f"sshd {DB_PW}\n", "x\n"],
    }

    def fake(cmd):
        key = tuple(cmd[:3]) if cmd[0] == "docker" else ("journalctl",)
        return iter(outputs[key]), lambda: 0

    monkeypatch.setattr(r, "run_cmd_lines", fake)
    out = io.StringIO()
    code = r.run(r.parse_args(["--secrets-dir", str(instance.sec), "--agent-config",
                               str(instance.cfg)]), out)
    text = out.getvalue()
    _assert_no_values(text)
    assert code == 1
    assert re.search(r"SHIPPED\t\S*smtp_password\tdocker:web\t1", text)
    assert re.search(r"JOURNAL\t\S*db-secret.json:password\t1", text)
    assert "SOURCE\tdocker\tweb\tapp\ti-0abc-web" in text
    assert "journal_hits=1" in text


def test_docker_logs_failure_is_incomplete(instance, monkeypatch):
    c = _container("web", "c" * 64, {"awslogs-group": "app"})
    monkeypatch.setattr(r, "list_containers", lambda run=None: ([c], []))
    monkeypatch.setattr(r, "cache_partial", lambda c: False)
    monkeypatch.setattr(r, "run_cmd_lines", lambda cmd: (iter([]), lambda: 1))
    code, out = instance()
    assert code == 2
    assert "UNCHECKED\tdocker:web\tdocker logs exit 1" in out


def test_docker_partial_cache_is_incomplete(instance, monkeypatch):
    c = _container("web", "c" * 64, {"awslogs-group": "app"})
    monkeypatch.setattr(r, "list_containers", lambda run=None: ([c], []))
    monkeypatch.setattr(r, "cache_partial", lambda c: True)
    monkeypatch.setattr(r, "run_cmd_lines", lambda cmd: (iter(["fine\n"]), lambda: 0))
    code, out = instance()
    assert code == 2
    assert re.search(r"UNCHECKED\tdocker:web\t.*cache", out)


def test_docker_bad_tag_is_unchecked(instance, monkeypatch):
    c = _container("web", "c" * 64, {"awslogs-group": "app", "tag": "{{.Labels}}"})
    monkeypatch.setattr(r, "list_containers", lambda run=None: ([c], []))
    monkeypatch.setattr(r, "cache_partial", lambda c: False)
    monkeypatch.setattr(r, "run_cmd_lines", lambda cmd: (iter(["fine\n"]), lambda: 0))
    code, out = instance()
    assert code == 2
    assert re.search(r"UNCHECKED\tdocker:web\t.*tag", out)


# ----------------------------------------------- the real program through sh

def test_real_program_through_shell(instance, tmp_path):
    """The command log_leak_check.py sends, run by sh: no stderr, no values."""
    import subprocess
    bindir = tmp_path / "bin"
    bindir.mkdir()
    os.symlink(sys.executable, bindir / "python3")   # no docker or journalctl on PATH
    with open(instance.logs / "cloud-init-output.log", "a") as fh:
        fh.write(f"+ docker run -e PASSWORD={DB_PW}\n")
    script = lib.build_command(lib.read_program(), [
        "--secrets-dir", str(instance.sec), "--agent-config", str(instance.cfg),
        "--no-journal", "--no-auto-files"])
    res = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True,
                         env={"PATH": str(bindir), "LANG": "C.UTF-8"})
    assert res.stderr == ""
    _assert_no_values(res.stdout)
    assert res.returncode == 1
    kept, suppressed = lib.filter_output(res.stdout)
    assert suppressed == 0
    assert lib.exit_code_for("Failed", res.returncode, kept) == 1
