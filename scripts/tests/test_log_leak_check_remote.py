"""Tests for the on-instance program log_leak_check_remote.py (no AWS, no root)."""
import gzip
import io
import json
import re

import pytest

import log_leak_check_remote as r

DB_PW = "Db-Pass-1234567890"
SMTP_PW = "SmtpSecretValue/+=xyz"
ADMIN_PW = "AdminPw#2026!!"
AKID = "AKIAEXAMPLEEXAMPLE12"
VALUES = (DB_PW, SMTP_PW, ADMIN_PW)


# ----------------------------------------------------------------- candidates

@pytest.mark.parametrize("key", [
    "password", "DB_PASSWORD", "smtp_password", "secret_access_key", "secret_key_base",
    "WEBUI_SECRET_KEY", "api_key", "app-key", "token", "pds_jwt_secret",
    "vapid_private_key", "AUTH_KEY", "camo_key", "avatar_salt", "zulip_org_key",
    "active_record_encryption_primary_key", "ENCRYPTION_KEY_SECRET",
])
def test_secret_keys(key):
    assert r.is_secret_key(key)


@pytest.mark.parametrize("key", [
    "access_key_id", "ACCESS_KEY_ID", "aws_access_key_id", "username", "host",
    "dbname", "vapid_public_key", "secret_arn", "zulip_org_id", "keyboard",
])
def test_not_secret_keys(key):
    assert not r.is_secret_key(key)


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
    assert got == {
        "/opt/oe/patterns/x.json:password": DB_PW,
        "/opt/oe/patterns/x.json:smtp_password": SMTP_PW,
        "/opt/oe/patterns/x.json:eight_token": "12345678",
        "/opt/oe/patterns/x.json:nested.admin.password": ADMIN_PW,
        "/opt/oe/patterns/x.json:list[0].api_key": "abcdefghij",
    }


def test_json_candidates_extra_key_regex():
    data = {"username": "someuser1", "license": "LIC-123456789"}
    assert r.json_candidates(data, "f") == []
    got = r.json_candidates(data, "f", re.compile("(?i)license"))
    assert got == [("f:license", "LIC-123456789")]


def test_ini_candidates():
    text = ("[secrets]\nrabbitmq_password = rabbitpw12345\n"
            "zulip_org_id = 1111-2222-3333\ncamo_key = camokey123456\nshort_secret = abc\n")
    got = dict(r.ini_candidates(text, "/etc/zulip/zulip-secrets.conf"))
    assert got == {
        "/etc/zulip/zulip-secrets.conf:[secrets].rabbitmq_password": "rabbitpw12345",
        "/etc/zulip/zulip-secrets.conf:[secrets].camo_key": "camokey123456",
    }


def test_needles_variants_and_dedup():
    needles = r.needles_for([("a:password", SMTP_PW), ("b:smtp_password", SMTP_PW),
                             ("c:password", DB_PW)])
    by_label = {lab: n for lab, n in needles}
    assert by_label["a:password,b:smtp_password"] == SMTP_PW
    assert by_label["a:password [urlencoded],b:smtp_password [urlencoded]"] == \
        "SmtpSecretValue%2F%2B%3Dxyz"
    assert by_label["c:password"] == DB_PW
    assert len(needles) == 3  # DB_PW has no distinct encoded forms besides itself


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


def test_multiline_events_filtered_as_a_whole():
    m = _matcher(ADMIN_PW)
    lines = ["[t1] create user", f"  password {ADMIN_PW}", "[t2] ok", f"  {ADMIN_PW}"]
    filters = r.compile_filters({"filters": [{"type": "exclude", "expression": "create user"}]})
    counts, total, kept = r.scan_lines(lines, m, filters, re.compile(r"^\["))
    assert (counts, total, kept) == ({0: 1}, 4, 2)


def test_url_encoded_form_is_counted():
    m = _matcher(SMTP_PW)
    counts, _, _ = r.scan_lines(["smtp://u:SmtpSecretValue%2F%2B%3Dxyz@host"], m)
    assert sum(counts.values()) == 1


def test_redact():
    m = _matcher(DB_PW)
    assert m.redact(f"path/{DB_PW}/x") == "path/[redacted]/x"
    assert r.Matcher([]).redact("x") == "x"


def test_rotated_siblings():
    names = ["syslog", "syslog.1", "syslog.2.gz", "syslog-20261225", "syslog-20261224.gz",
             "syslog.bak", "syslogx.1"]
    got = r.rotated_siblings("/var/log/syslog", listdir=lambda d: names)
    assert got == ["/var/log/syslog-20261224.gz", "/var/log/syslog-20261225",
                   "/var/log/syslog.1", "/var/log/syslog.2.gz"]


def test_stream_name():
    assert r.stream_name({}, "i-1", "h") == "i-1"
    assert r.stream_name({"log_stream_name": "{instance_id}-/var/log/syslog"}, "i-1", "h") == \
        "i-1-/var/log/syslog"


def test_docker_awslogs_containers():
    inspect = [
        {"Name": "/web", "Id": "abc", "HostConfig": {"LogConfig": {
            "Type": "awslogs", "Config": {"awslogs-group": "g", "awslogs-stream": "i-1-web"}}}},
        {"Name": "/db", "Id": "def", "HostConfig": {"LogConfig": {"Type": "json-file"}}},
        {"Name": "/api", "Id": "ghi", "HostConfig": {"LogConfig": {
            "Type": "awslogs", "Config": {"awslogs-group": "g"}}}},
    ]

    class Res:
        def __init__(self, out):
            self.stdout = out

    def run(cmd, **kw):
        if cmd[:2] == ["docker", "ps"]:
            return Res("abc\ndef\nghi\n")
        return Res(json.dumps(inspect))

    assert r.docker_awslogs_containers(run) == [("web", "abc", "g", "i-1-web"),
                                                ("api", "ghi", "g", "ghi")]

    def missing(cmd, **kw):
        raise FileNotFoundError

    assert r.docker_awslogs_containers(missing) is None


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
    cfg = {"logs": {"logs_collected": {"files": {"collect_list": [
        {"file_path": str(logs / "cloud-init-output.log"), "log_group_name": "sys",
         "log_stream_name": "{instance_id}-/var/log/cloud-init-output.log"},
        {"file_path": str(logs / "*.log"), "log_group_name": "app",
         "filters": [{"type": "exclude", "expression": "User password:"}]},
    ]}}}}
    cfg_path = tmp_path / "agent.json"
    cfg_path.write_text(json.dumps(cfg))
    monkeypatch.setattr(r, "docker_awslogs_containers", lambda: None)
    monkeypatch.setattr(r, "AUTO_INI_FILES", ())
    monkeypatch.setattr(r, "instance_identity", lambda: ("i-0abc", "host"))

    def go(*extra):
        out = io.StringIO()
        args = r.parse_args(["--secrets-dir", str(sec), "--agent-config", str(cfg_path),
                             "--no-journal", *extra])
        code = r.run(args, out)
        return code, out.getvalue()

    go.logs = logs
    go.sec = sec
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


def test_leak_in_shipped_file(instance):
    with open(instance.logs / "cloud-init-output.log", "a") as fh:
        fh.write(f"+ docker run -e PASSWORD={DB_PW} -e SMTP={SMTP_PW}\n")
    code, out = instance()
    _assert_no_values(out)
    assert code == 1
    assert re.search(r"SHIPPED\t\S*db-secret.json:password\t\S*cloud-init-output.log\t1", out)
    assert re.search(r"SHIPPED\t\S*instance.json:smtp_password\t\S*cloud-init-output.log\t1", out)
    assert "result=LEAK" in out


def test_leak_in_rotated_gzip(instance):
    with gzip.open(instance.logs / "app.log.2.gz", "wt") as fh:
        fh.write(f"old line {ADMIN_PW}\n")
    code, out = instance()
    _assert_no_values(out)
    assert code == 1
    assert re.search(r"SHIPPED\t\S*admin_password\t\S*app.log.2.gz\t1", out)


def test_unreadable_secrets_file_is_incomplete(instance):
    (instance.sec / "broken.json").write_text("{not json " + DB_PW)
    code, out = instance()
    _assert_no_values(out)
    assert code == 2
    assert "UNCHECKED" in out and "secrets file unreadable: JSONDecodeError" in out


def test_no_candidates_is_incomplete(tmp_path, monkeypatch):
    monkeypatch.setattr(r, "AUTO_INI_FILES", ())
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


def test_main_never_prints_exception_messages(monkeypatch, capsys):
    def boom(args, out=None):
        raise RuntimeError(f"value was {DB_PW}")
    monkeypatch.setattr(r, "run", boom)
    assert r.main(["--no-journal"]) == 2
    captured = capsys.readouterr()
    assert DB_PW not in captured.out + captured.err
    assert "ERROR\tcheck aborted: RuntimeError" in captured.out


def test_docker_and_journal(instance, monkeypatch):
    monkeypatch.setattr(r, "docker_awslogs_containers",
                        lambda: [("web", "cid", "app", "i-0abc-web")])
    outputs = {
        ("docker", "logs", "cid"): [f"login ok token {SMTP_PW}\n"],
        ("journalctl",): [f"sshd {DB_PW}\n", "x\n"],
    }

    def fake(cmd):
        key = tuple(cmd[:3]) if cmd[0] == "docker" else ("journalctl",)
        return iter(outputs[key]), lambda: 0

    monkeypatch.setattr(r, "run_cmd_lines", fake)
    out = io.StringIO()
    sec, cfg = instance.sec, instance.logs.parent / "agent.json"
    code = r.run(r.parse_args(["--secrets-dir", str(sec), "--agent-config", str(cfg)]), out)
    text = out.getvalue()
    _assert_no_values(text)
    assert code == 1
    assert re.search(r"SHIPPED\t\S*smtp_password\tdocker:web\t1", text)
    assert re.search(r"JOURNAL\t\S*db-secret.json:password\t1", text)
    assert "journal_hits=1" in text


def test_docker_logs_failure_is_incomplete(instance, monkeypatch):
    monkeypatch.setattr(r, "docker_awslogs_containers",
                        lambda: [("web", "cid", "app", "i-0abc-web")])
    monkeypatch.setattr(r, "run_cmd_lines", lambda cmd: (iter([]), lambda: 1))
    code, out = instance()
    assert code == 2
    assert "UNCHECKED\tdocker:web\tdocker logs exit 1" in out
