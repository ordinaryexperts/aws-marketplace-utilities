#!/usr/bin/env python3
"""Check that a file is a usable CloudFormation template before it is published.

    cfn_template_check.py <template> [--require-parameter NAME ...]

Exit 0 when the file is a CloudFormation template: not empty, parses as YAML or
JSON, has a top-level mapping with a non-empty ``Resources`` mapping in which
every resource has a string ``Type``, and, if asked, declares each
``--require-parameter`` in ``Parameters``. Exit 1 otherwise, with the reason on
stderr. ``publish-template.sh`` runs it on the ``cdk synth`` output and uploads
nothing unless it passes, and ``marketplace.py submit`` uses
``check_template`` the same way.

Short-form intrinsic tags (``!Ref``, ``!Sub``, ``!GetAtt`` ...) are accepted:
``cdk synth`` writes the long ``Fn::`` form, but a hand-written template may
not. Only PyYAML is needed (bundled in the devenv image).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Iterable

import yaml


class TemplateError(ValueError):
    """The file is not a publishable CloudFormation template."""


class _CfnLoader(yaml.SafeLoader):
    """SafeLoader that accepts CloudFormation short-form tags."""


def _construct_cfn_tag(loader: yaml.SafeLoader, tag_suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    name = "Ref" if tag_suffix == "Ref" else f"Fn::{tag_suffix}"
    return {name: value}


_CfnLoader.add_multi_constructor("!", _construct_cfn_tag)


def parse_template(text: str) -> dict[str, Any]:
    """Parse template text and check its shape. Raises TemplateError."""
    if not text.strip():
        raise TemplateError("template is empty")
    try:
        template = yaml.load(text, Loader=_CfnLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        raise TemplateError(f"template is not valid YAML/JSON: {exc}") from exc
    if not isinstance(template, dict):
        raise TemplateError(
            f"template top level is a {type(template).__name__}, not a mapping"
        )
    resources = template.get("Resources")
    if resources is None:
        raise TemplateError("template has no Resources section")
    if not isinstance(resources, dict) or not resources:
        raise TemplateError("template Resources section is empty or not a mapping")
    for logical_id, resource in resources.items():
        if not isinstance(resource, dict) or not isinstance(resource.get("Type"), str):
            raise TemplateError(f"resource {logical_id!r} has no Type")
    parameters = template.get("Parameters", {})
    if parameters is not None and not isinstance(parameters, dict):
        raise TemplateError("template Parameters section is not a mapping")
    return template


def check_template(path: str | Path, require_parameters: Iterable[str] = ()) -> dict[str, Any]:
    """Read and check the template at ``path``. Raises TemplateError."""
    path = Path(path)
    if not path.is_file():
        raise TemplateError(f"{path} not found")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TemplateError(f"cannot read {path}: {exc}") from exc
    template = parse_template(text)
    parameters = template.get("Parameters") or {}
    missing = [p for p in require_parameters if p not in parameters]
    if missing:
        raise TemplateError(f"template is missing parameter(s): {', '.join(missing)}")
    return template


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("template")
    parser.add_argument(
        "--require-parameter",
        action="append",
        default=[],
        metavar="NAME",
        help="fail unless the template declares this parameter (repeatable)",
    )
    args = parser.parse_args(argv)
    try:
        template = check_template(args.template, args.require_parameter)
    except TemplateError as exc:
        print(f"Error: {args.template}: {exc}", file=sys.stderr)
        return 1
    print(
        f"{args.template}: CloudFormation template OK "
        f"({len(template['Resources'])} resources, "
        f"{len(template.get('Parameters') or {})} parameters)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
