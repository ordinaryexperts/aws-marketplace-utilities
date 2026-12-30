#!/usr/bin/env bash
#
# Upload the pattern's diagram.png to s3://<bucket>/<pattern>/<version>/diagram.png.
#
#   publish-diagram.sh [VERSION]
#
# Bucket, pattern and version are resolved as in publish-template.sh. Nothing
# is uploaded unless diagram.png exists, is not empty and is a PNG file.
#
# Canonical copy: aws-marketplace-utilities/scripts/. The devenv image bundles
# a copy in /scripts; keep them in sync.
#
# CODE_DIR (default /code) is the pattern repo root; tests override it.

set -euo pipefail

CODE_DIR="${CODE_DIR:-/code}"

die() {
    echo "Error: $*" >&2
    exit 1
}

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

DIAGRAM="$CODE_DIR/diagram.png"
[ -s "$DIAGRAM" ] || die "$DIAGRAM is missing or empty; nothing uploaded"
# PNG signature: 89 50 4E 47 0D 0A 1A 0A
[ "$(head -c 8 "$DIAGRAM" | od -An -tx1 | tr -d ' \n')" = "89504e470d0a1a0a" ] \
    || die "$DIAGRAM is not a PNG file; nothing uploaded"

aws s3 cp "$DIAGRAM" \
    "s3://$BUCKET/$PATTERN/$VERSION/diagram.png" \
    --acl public-read \
    || die "upload to s3://$BUCKET/$PATTERN/$VERSION/diagram.png failed"
echo "Copied to https://$BUCKET.s3.amazonaws.com/$PATTERN/$VERSION/diagram.png"
