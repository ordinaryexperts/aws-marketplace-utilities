#!/usr/bin/env bash
#
# Synthesize the pattern's CloudFormation template and upload it to
# s3://<bucket>/<pattern>/<version>/template.yaml.
#
#   publish-template.sh [VERSION]
#
# VERSION defaults to `git describe`. The bucket and pattern come from
# template_bucket / template_pattern in marketplace_config.yaml, falling back
# to the shared artifacts bucket and the cdk/<pattern>/ directory name.
#
# Nothing is uploaded unless `cdk synth` succeeds and its output passes
# cfn_template_check.py (not empty, valid YAML/JSON, non-empty Resources, and
# the parameters named in REQUIRE_PARAMETERS, space-separated, if set). The
# checked template is left in dist/template.yaml. With SKIP_IF_PUBLISHED=1 an
# already-published, byte-identical template is reused instead of uploaded.
#
# Canonical copy: aws-marketplace-utilities/scripts/. The devenv image bundles
# a copy in /scripts; keep them in sync.
#
# CODE_DIR (default /code) is the pattern repo root; tests override it.

set -euo pipefail

CODE_DIR="${CODE_DIR:-/code}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CHECK="$SCRIPT_DIR/cfn_template_check.py"

die() {
    echo "Error: $*" >&2
    exit 1
}

[ -f "$CHECK" ] || die "$CHECK not found"
cd "$CODE_DIR" || die "cannot cd to $CODE_DIR"

if [ "$#" -gt 1 ]; then
    die "usage: $0 [VERSION]"
elif [ "$#" -eq 1 ]; then
    VERSION="$1"
else
    VERSION="$(git -c safe.directory="$CODE_DIR" describe)" \
        || die "git describe failed; pass the version as an argument"
fi
[ -n "$VERSION" ] || die "version is empty"

# Defaults preserved for repos without marketplace_config.yaml
BUCKET="ordinary-experts-aws-marketplace-pattern-artifacts"
PATTERN=""

# If marketplace_config.yaml is present, let it override the bucket/pattern.
# This keeps marketplace.py (which reads the same config) and this script in
# sync. A config that cannot be read is an error, not a silent fallback to the
# default bucket.
if [ -f "$CODE_DIR/marketplace_config.yaml" ]; then
    CFG="$(python3 - "$CODE_DIR/marketplace_config.yaml" <<'EOF'
import sys
import yaml
with open(sys.argv[1]) as f:
    c = yaml.safe_load(f) or {}
if not isinstance(c, dict):
    sys.exit("marketplace_config.yaml is not a mapping")
print(c.get("template_bucket") or "")
print(c.get("template_pattern") or "")
EOF
)" || die "cannot read $CODE_DIR/marketplace_config.yaml"
    CFG_BUCKET="$(sed -n 1p <<<"$CFG")"
    CFG_PATTERN="$(sed -n 2p <<<"$CFG")"
    if [ -n "$CFG_BUCKET" ]; then BUCKET="$CFG_BUCKET"; fi
    if [ -n "$CFG_PATTERN" ]; then PATTERN="$CFG_PATTERN"; fi
fi

if [ -z "$PATTERN" ]; then
    shopt -s nullglob
    STACKS=(cdk/*/*_stack.py)
    shopt -u nullglob
    if [ "${#STACKS[@]}" -ne 1 ]; then
        die "cannot derive the pattern name: expected one cdk/*/*_stack.py, found ${#STACKS[@]}; set template_pattern in marketplace_config.yaml"
    fi
    PATTERN="$(cut -d/ -f2 <<<"${STACKS[0]}")"
fi

mkdir -p "$CODE_DIR/dist"
TEMPLATE="$CODE_DIR/dist/template.yaml"
SYNTH_OUT="$(mktemp "$CODE_DIR/dist/template.yaml.XXXXXX")"
trap 'rm -f "$SYNTH_OUT"' EXIT

# Synthesize to a temporary file so a failed synth never leaves an empty or
# partial dist/template.yaml behind.
if ! (cd "$CODE_DIR/cdk" && TEMPLATE_VERSION="$VERSION" cdk synth \
        --version-reporting false \
        --path-metadata false \
        --asset-metadata false) > "$SYNTH_OUT"; then
    die "cdk synth failed; nothing uploaded"
fi

CHECK_ARGS=()
for p in ${REQUIRE_PARAMETERS:-}; do
    CHECK_ARGS+=(--require-parameter "$p")
done
python3 "$CHECK" "$SYNTH_OUT" "${CHECK_ARGS[@]}" \
    || die "cdk synth output is not a publishable CloudFormation template; nothing uploaded"

chmod 644 "$SYNTH_OUT"
mv "$SYNTH_OUT" "$TEMPLATE"
trap - EXIT

DEST="s3://$BUCKET/$PATTERN/$VERSION/template.yaml"
URL="https://$BUCKET.s3.amazonaws.com/$PATTERN/$VERSION/template.yaml"

# SKIP_IF_PUBLISHED=1: if the public copy is byte-identical to this synth,
# use it and upload nothing. marketplace-submit runs with prod credentials,
# which cannot write to the artifacts bucket (it lives in the dev account),
# so the template is published under dev first and the submit reuses it.
# The public copy is read anonymously, the way Marketplace and customers
# read it.
if [ "${SKIP_IF_PUBLISHED:-}" = "1" ]; then
    PUBLISHED="$(mktemp "$CODE_DIR/dist/published.yaml.XXXXXX")"
    trap 'rm -f "$PUBLISHED"' EXIT
    if aws s3 cp "$DEST" "$PUBLISHED" --no-sign-request --only-show-errors 2>/dev/null \
            && cmp -s "$TEMPLATE" "$PUBLISHED"; then
        echo "Already published, unchanged: $URL"
        exit 0
    fi
    rm -f "$PUBLISHED"
    trap - EXIT
fi

aws s3 cp "$TEMPLATE" "$DEST" --acl public-read \
    || die "upload to $DEST failed"
echo "Copied to $URL"
