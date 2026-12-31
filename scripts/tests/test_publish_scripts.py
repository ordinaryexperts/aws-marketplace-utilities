"""publish-template.sh / publish-diagram.sh with cdk, aws and git stubbed on PATH.

No AWS calls: the `aws` stub records its arguments and the file it was asked
to upload, so the tests can see whether anything would have been uploaded.
"""
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
# A devenv checkout to compare the bundled copies against: DEVENV_DIR, or the
# sibling checkout next to this repo.
DEVENV_SCRIPTS = (
    Path(os.environ["DEVENV_DIR"])
    if os.environ.get("DEVENV_DIR")
    else SCRIPTS.parent.parent / "aws-marketplace-patterns-devenv"
) / "scripts"

VALID_TEMPLATE = """\
Parameters:
  AsgAmiIdv100:
    Type: AWS::EC2::Image::Id
Resources:
  Bucket:
    Type: AWS::S3::Bucket
"""

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

CDK_STUB = """\
#!/usr/bin/env bash
# Writes $STUB_CDK_OUTPUT (a file) to stdout, then exits $STUB_CDK_EXIT.
echo "cdk $* TEMPLATE_VERSION=$TEMPLATE_VERSION pwd=$PWD" >> "$STUB_LOG"
if [ -n "${STUB_CDK_OUTPUT:-}" ]; then cat "$STUB_CDK_OUTPUT"; fi
echo "cdk stub stderr noise" >&2
exit "${STUB_CDK_EXIT:-0}"
"""

AWS_STUB = """\
#!/usr/bin/env bash
# `aws s3 cp s3://... <file>` downloads $STUB_PUBLISHED (fails if unset or
# missing); `aws s3 cp <file> s3://...` records the upload and exits
# $STUB_AWS_EXIT.
echo "aws $*" >> "$STUB_LOG"
if [ "$1 $2" = "s3 cp" ] && [ "${3#s3://}" != "$3" ]; then
    [ -n "${STUB_PUBLISHED:-}" ] && [ -f "$STUB_PUBLISHED" ] || exit 1
    cp "$STUB_PUBLISHED" "$4"
    exit 0
fi
if [ "$1 $2" = "s3 cp" ]; then cp "$3" "$STUB_UPLOADED"; fi
exit "${STUB_AWS_EXIT:-0}"
"""

GIT_STUB = """\
#!/usr/bin/env bash
echo "git $*" >> "$STUB_LOG"
if [ -n "${STUB_GIT_DESCRIBE:-}" ]; then echo "$STUB_GIT_DESCRIBE"; exit 0; fi
echo "fatal: No names found, cannot describe anything." >&2
exit 128
"""


def _write_exec(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture
def env(tmp_path):
    """A fake pattern repo (CODE_DIR) and a PATH with stubbed cdk/aws/git."""
    code = tmp_path / "code"
    (code / "cdk" / "myapp").mkdir(parents=True)
    (code / "cdk" / "myapp" / "myapp_stack.py").write_text("# stack\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_exec(bin_dir / "cdk", CDK_STUB)
    _write_exec(bin_dir / "aws", AWS_STUB)
    _write_exec(bin_dir / "git", GIT_STUB)
    # The scripts run `python3` and import yaml: use the interpreter running
    # the tests, which has PyYAML.
    (bin_dir / "python3").symlink_to(sys.executable)
    synth = tmp_path / "synth.out"
    synth.write_text(VALID_TEMPLATE)
    e = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "CODE_DIR": str(code),
        "STUB_LOG": str(tmp_path / "calls.log"),
        "STUB_UPLOADED": str(tmp_path / "uploaded"),
        "STUB_CDK_OUTPUT": str(synth),
    }
    return {"env": e, "code": code, "tmp": tmp_path, "synth": synth}


def run(script, env, *args, **extra):
    e = dict(env["env"], **extra)
    return subprocess.run(
        ["bash", str(SCRIPTS / script), *args],
        env=e,
        capture_output=True,
        text=True,
        cwd=env["tmp"],
    )


def calls(env):
    log = env["tmp"] / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


def aws_calls(env):
    return [c for c in calls(env) if c.startswith("aws ")]


def dist_files(env):
    dist = env["code"] / "dist"
    return sorted(p.name for p in dist.iterdir()) if dist.exists() else []


# --- publish-template.sh ----------------------------------------------------


def test_valid_template_is_uploaded(env):
    r = run("publish-template.sh", env, "1.0.0")
    assert r.returncode == 0, r.stderr
    assert aws_calls(env) == [
        f"aws s3 cp {env['code']}/dist/template.yaml "
        "s3://ordinary-experts-aws-marketplace-pattern-artifacts/myapp/1.0.0/template.yaml "
        "--acl public-read"
    ]
    assert (env["tmp"] / "uploaded").read_text() == VALID_TEMPLATE
    assert (env["code"] / "dist" / "template.yaml").read_text() == VALID_TEMPLATE
    assert dist_files(env) == ["template.yaml"]
    assert r.stdout.strip().endswith(
        "Copied to https://ordinary-experts-aws-marketplace-pattern-artifacts"
        ".s3.amazonaws.com/myapp/1.0.0/template.yaml"
    )
    cdk = [c for c in calls(env) if c.startswith("cdk ")]
    assert cdk == [
        "cdk synth --version-reporting false --path-metadata false --asset-metadata false "
        f"TEMPLATE_VERSION=1.0.0 pwd={env['code']}/cdk"
    ]


def test_empty_synth_output_is_not_uploaded(env):
    """The reported bug: cdk synth writes nothing, the script still uploaded."""
    env["synth"].write_text("")
    r = run("publish-template.sh", env, "1.0.0")
    assert r.returncode != 0
    assert "template is empty" in r.stderr
    assert "nothing uploaded" in r.stderr
    assert aws_calls(env) == []
    assert "Copied to" not in r.stdout
    assert dist_files(env) == []


def test_failed_synth_is_not_uploaded_even_with_output(env):
    """cdk exits non-zero: its stdout is not trusted, even if it looks valid."""
    r = run("publish-template.sh", env, "1.0.0", STUB_CDK_EXIT="1")
    assert r.returncode != 0
    assert "cdk synth failed" in r.stderr
    assert aws_calls(env) == []
    assert dist_files(env) == []


def test_failed_synth_keeps_previous_dist_template(env):
    dist = env["code"] / "dist"
    dist.mkdir()
    (dist / "template.yaml").write_text(VALID_TEMPLATE)
    env["synth"].write_text("")
    r = run("publish-template.sh", env, "1.0.0", STUB_CDK_EXIT="1")
    assert r.returncode != 0
    assert (dist / "template.yaml").read_text() == VALID_TEMPLATE
    assert dist_files(env) == ["template.yaml"]


@pytest.mark.parametrize(
    "output, message",
    [
        ("Parameters: {}\n", "no Resources"),
        ("Resources: {}\n", "empty or not a mapping"),
        ("Resources: [oops\n", "not valid YAML"),
        ("Synthesis error: something went wrong\n", "no Resources"),
        ("Error: no stacks\n", "no Resources"),
        ("Subprocess exited with error 1\n", "not a mapping"),
    ],
)
def test_invalid_synth_output_is_not_uploaded(env, output, message):
    env["synth"].write_text(output)
    r = run("publish-template.sh", env, "1.0.0")
    assert r.returncode != 0
    assert message in r.stderr
    assert aws_calls(env) == []


def test_missing_cdk_is_not_uploaded(env):
    (env["tmp"] / "bin" / "cdk").unlink()
    r = run(
        "publish-template.sh", env, "1.0.0",
        PATH=f"{env['tmp'] / 'bin'}{os.pathsep}/usr/bin{os.pathsep}/bin",
    )
    assert r.returncode != 0
    assert aws_calls(env) == []


def test_required_parameters(env):
    r = run("publish-template.sh", env, "1.0.0", REQUIRE_PARAMETERS="AsgAmiIdv100")
    assert r.returncode == 0, r.stderr
    r = run("publish-template.sh", env, "1.0.1", REQUIRE_PARAMETERS="AsgAmiIdv101")
    assert r.returncode != 0
    assert "missing parameter(s): AsgAmiIdv101" in r.stderr
    assert len(aws_calls(env)) == 1  # only the first run uploaded


def test_upload_failure_fails_the_script(env):
    r = run("publish-template.sh", env, "1.0.0", STUB_AWS_EXIT="1")
    assert r.returncode != 0
    assert "upload to s3://" in r.stderr
    assert "Copied to" not in r.stdout


PUBLISHED_URL = (
    "https://ordinary-experts-aws-marketplace-pattern-artifacts"
    ".s3.amazonaws.com/myapp/1.0.0/template.yaml"
)
PUBLISHED_S3 = "s3://ordinary-experts-aws-marketplace-pattern-artifacts/myapp/1.0.0/template.yaml"


def test_skip_if_published_reuses_identical_template(env):
    published = env["tmp"] / "published"
    published.write_text(VALID_TEMPLATE)
    r = run("publish-template.sh", env, "1.0.0",
            SKIP_IF_PUBLISHED="1", STUB_PUBLISHED=str(published), STUB_AWS_EXIT="1")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().endswith(f"Already published, unchanged: {PUBLISHED_URL}")
    assert [c for c in aws_calls(env) if "--acl" in c] == []  # nothing uploaded
    assert any(c.startswith(f"aws s3 cp {PUBLISHED_S3} ") and "--no-sign-request" in c
               for c in aws_calls(env))
    assert dist_files(env) == ["template.yaml"]  # temp download removed


def test_skip_if_published_uploads_when_different(env):
    published = env["tmp"] / "published"
    published.write_text(VALID_TEMPLATE + "# older\n")
    r = run("publish-template.sh", env, "1.0.0",
            SKIP_IF_PUBLISHED="1", STUB_PUBLISHED=str(published))
    assert r.returncode == 0, r.stderr
    assert (env["tmp"] / "uploaded").read_text() == VALID_TEMPLATE
    assert r.stdout.strip().endswith(f"Copied to {PUBLISHED_URL}")
    assert dist_files(env) == ["template.yaml"]


def test_skip_if_published_uploads_when_missing(env):
    r = run("publish-template.sh", env, "1.0.0", SKIP_IF_PUBLISHED="1")
    assert r.returncode == 0, r.stderr
    assert (env["tmp"] / "uploaded").read_text() == VALID_TEMPLATE
    assert r.stdout.strip().endswith(f"Copied to {PUBLISHED_URL}")


def test_skip_if_published_different_and_upload_denied_fails(env):
    published = env["tmp"] / "published"
    published.write_text("Resources: {}\n")
    r = run("publish-template.sh", env, "1.0.0",
            SKIP_IF_PUBLISHED="1", STUB_PUBLISHED=str(published), STUB_AWS_EXIT="1")
    assert r.returncode != 0
    assert "upload to s3://" in r.stderr
    assert "Already published" not in r.stdout


def test_without_skip_if_published_always_uploads(env):
    published = env["tmp"] / "published"
    published.write_text(VALID_TEMPLATE)
    r = run("publish-template.sh", env, "1.0.0", STUB_PUBLISHED=str(published))
    assert r.returncode == 0, r.stderr
    assert len(aws_calls(env)) == 1
    assert (env["tmp"] / "uploaded").read_text() == VALID_TEMPLATE


def test_version_from_git_describe(env):
    r = run("publish-template.sh", env, STUB_GIT_DESCRIBE="2.3.4")
    assert r.returncode == 0, r.stderr
    assert "/myapp/2.3.4/template.yaml" in aws_calls(env)[0]


def test_git_describe_failure_is_not_uploaded(env):
    r = run("publish-template.sh", env)
    assert r.returncode != 0
    assert "git describe failed" in r.stderr
    assert not [c for c in calls(env) if c.startswith(("cdk ", "aws "))]


def test_empty_version_argument(env):
    r = run("publish-template.sh", env, "")
    assert r.returncode != 0
    assert "version is empty" in r.stderr
    assert aws_calls(env) == []


def test_marketplace_config_overrides_bucket_and_pattern(env):
    (env["code"] / "marketplace_config.yaml").write_text(
        "template_bucket: other-bucket\ntemplate_pattern: other-pattern\n"
    )
    r = run("publish-template.sh", env, "1.0.0")
    assert r.returncode == 0, r.stderr
    assert "s3://other-bucket/other-pattern/1.0.0/template.yaml" in aws_calls(env)[0]
    assert "https://other-bucket.s3.amazonaws.com/other-pattern/1.0.0/" in r.stdout


def test_unreadable_marketplace_config_is_an_error(env):
    (env["code"] / "marketplace_config.yaml").write_text("template_bucket: [unclosed\n")
    r = run("publish-template.sh", env, "1.0.0")
    assert r.returncode != 0
    assert "cannot read" in r.stderr
    assert aws_calls(env) == []


def test_pattern_name_must_be_unambiguous(env):
    (env["code"] / "cdk" / "other").mkdir()
    (env["code"] / "cdk" / "other" / "other_stack.py").write_text("")
    r = run("publish-template.sh", env, "1.0.0")
    assert r.returncode != 0
    assert "found 2" in r.stderr
    assert aws_calls(env) == []


def test_no_stack_and_no_config(env):
    shutil.rmtree(env["code"] / "cdk" / "myapp")
    r = run("publish-template.sh", env, "1.0.0")
    assert r.returncode != 0
    assert "found 0" in r.stderr
    assert aws_calls(env) == []


# --- publish-diagram.sh -----------------------------------------------------


def test_diagram_is_uploaded(env):
    (env["code"] / "diagram.png").write_bytes(PNG)
    r = run("publish-diagram.sh", env, "1.0.0")
    assert r.returncode == 0, r.stderr
    assert aws_calls(env) == [
        f"aws s3 cp {env['code']}/diagram.png "
        "s3://ordinary-experts-aws-marketplace-pattern-artifacts/myapp/1.0.0/diagram.png "
        "--acl public-read"
    ]


@pytest.mark.parametrize("content", [None, b"", b"not a png at all"])
def test_bad_diagram_is_not_uploaded(env, content):
    if content is not None:
        (env["code"] / "diagram.png").write_bytes(content)
    r = run("publish-diagram.sh", env, "1.0.0")
    assert r.returncode != 0
    assert "nothing uploaded" in r.stderr
    assert aws_calls(env) == []


def test_diagram_upload_failure_fails_the_script(env):
    (env["code"] / "diagram.png").write_bytes(PNG)
    r = run("publish-diagram.sh", env, "1.0.0", STUB_AWS_EXIT="1")
    assert r.returncode != 0
    assert "Copied to" not in r.stdout


# --- devenv copies ------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["publish-template.sh", "publish-diagram.sh", "cfn_template_check.py"]
)
def test_devenv_copy_matches(name):
    """The devenv image bundles these scripts; its copies must not drift."""
    copy = DEVENV_SCRIPTS / name
    if not DEVENV_SCRIPTS.is_dir():
        pytest.skip(f"no devenv checkout at {DEVENV_SCRIPTS.parent} (set DEVENV_DIR)")
    if not (DEVENV_SCRIPTS / "cfn_template_check.py").is_file():
        pytest.skip(f"{DEVENV_SCRIPTS.parent} predates the synced scripts (set DEVENV_DIR)")
    assert copy.is_file(), f"{copy} missing"
    assert copy.read_bytes() == (SCRIPTS / name).read_bytes(), f"{copy} differs from {SCRIPTS / name}"
