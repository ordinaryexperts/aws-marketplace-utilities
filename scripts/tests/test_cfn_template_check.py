import json

import pytest

import cfn_template_check as chk

VALID_YAML = """\
AWSTemplateFormatVersion: '2010-09-09'
Parameters:
  AsgAmiIdv310:
    Type: String
Resources:
  Bucket:
    Type: AWS::S3::Bucket
    Properties:
      BucketName: !Sub "${AWS::StackName}-bucket"
"""


def write(tmp_path, text, name="template.yaml"):
    p = tmp_path / name
    p.write_text(text)
    return p


def test_valid_yaml_passes(tmp_path):
    t = chk.check_template(write(tmp_path, VALID_YAML))
    assert t["Resources"]["Bucket"]["Properties"]["BucketName"] == {
        "Fn::Sub": "${AWS::StackName}-bucket"
    }


def test_valid_json_passes(tmp_path):
    doc = {"Resources": {"Topic": {"Type": "AWS::SNS::Topic"}}}
    chk.check_template(write(tmp_path, json.dumps(doc), "t.json"))


def test_short_form_tags_sequence_and_mapping(tmp_path):
    text = (
        "Resources:\n"
        "  R:\n"
        "    Type: AWS::SNS::Topic\n"
        "    Properties:\n"
        "      A: !GetAtt [X, Arn]\n"
        "      B: !Ref X\n"
        "      C: !Transform {Name: Foo}\n"
    )
    props = chk.check_template(write(tmp_path, text))["Resources"]["R"]["Properties"]
    assert props == {
        "A": {"Fn::GetAtt": ["X", "Arn"]},
        "B": {"Ref": "X"},
        "C": {"Fn::Transform": {"Name": "Foo"}},
    }


@pytest.mark.parametrize(
    "text, message",
    [
        ("", "empty"),
        ("   \n\n", "empty"),
        ("Resources: [unclosed\n", "not valid YAML"),
        ("just a string\n", "not a mapping"),
        ("- a\n- b\n", "not a mapping"),
        ("AWSTemplateFormatVersion: '2010-09-09'\nParameters: {}\n", "no Resources"),
        ("Resources: {}\n", "empty or not a mapping"),
        ("Resources:\n", "no Resources"),
        ("Resources: [a]\n", "empty or not a mapping"),
        ("Resources:\n  R:\n    Properties: {}\n", "'R' has no Type"),
        ("Resources:\n  R: x\n", "'R' has no Type"),
        ("Parameters: [a]\nResources:\n  R:\n    Type: AWS::SNS::Topic\n", "Parameters"),
    ],
)
def test_invalid_templates_fail(tmp_path, text, message):
    with pytest.raises(chk.TemplateError, match=message):
        chk.check_template(write(tmp_path, text))


def test_missing_file(tmp_path):
    with pytest.raises(chk.TemplateError, match="not found"):
        chk.check_template(tmp_path / "nope.yaml")


def test_directory_is_not_a_template(tmp_path):
    with pytest.raises(chk.TemplateError, match="not found"):
        chk.check_template(tmp_path)


def test_required_parameter(tmp_path):
    p = write(tmp_path, VALID_YAML)
    chk.check_template(p, ["AsgAmiIdv310"])
    with pytest.raises(chk.TemplateError, match="AsgAmiIdv311"):
        chk.check_template(p, ["AsgAmiIdv310", "AsgAmiIdv311"])


def test_required_parameter_without_parameters_section(tmp_path):
    p = write(tmp_path, "Resources:\n  R:\n    Type: AWS::SNS::Topic\n")
    with pytest.raises(chk.TemplateError, match="AsgAmiIdv310"):
        chk.check_template(p, ["AsgAmiIdv310"])


def test_main_exit_codes(tmp_path, capsys):
    good = write(tmp_path, VALID_YAML)
    empty = write(tmp_path, "", "empty.yaml")
    assert chk.main([str(good)]) == 0
    assert "1 resources, 1 parameters" in capsys.readouterr().out
    assert chk.main([str(empty)]) == 1
    assert "template is empty" in capsys.readouterr().err
    assert chk.main([str(good), "--require-parameter", "Missing"]) == 1
