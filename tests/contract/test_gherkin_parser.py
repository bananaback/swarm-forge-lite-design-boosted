"""The gherkin-parser wrapper and the canonical parser's tag contract."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[2]
WRAPPER = PACK / "tools" / "shared" / "gherkin-parser"
sys.path.insert(0, str(PACK / "tools"))

from aps import gherkin

FEATURE = """\
Feature: wrapper cwd
  Scenario: parse from a cwd that holds the wrapper
    Given a feature file
    Then the parser writes one IR
"""

UNTAGGED = """\
Feature: plain
  Scenario: plain scenario
    Given a step
"""

UNTAGGED_JSON = """\
{
  "name": "plain",
  "scenarios": [
    {
      "name": "plain scenario",
      "steps": [
        {
          "keyword": "Given",
          "text": "a step"
        }
      ],
      "examples": []
    }
  ]
}
"""

TAGGED = """\
@real_timer @soak
Feature: tagged feature
  @fast
  Scenario: tagged scenario
    Given a step
  @slow @fast
  Scenario Outline: tagged outline
    Given a step for <name>

  Examples:
    | name |
    | one  |
"""


@pytest.mark.parametrize("cwd", ["shared", "tmp"])
def test_wrapper_parses_from_any_working_directory(tmp_path, cwd):
    feature = tmp_path / "sample.feature"
    feature.write_text(FEATURE, encoding="utf-8")
    output = tmp_path / "sample.json"
    working_dir = (PACK / "tools" / "shared") if cwd == "shared" else tmp_path
    result = subprocess.run(
        [str(WRAPPER), str(feature), str(output)],
        cwd=working_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert output.is_file()


def test_wrapper_writes_feature_and_scenario_tags(tmp_path):
    feature = tmp_path / "tagged.feature"
    feature.write_text(TAGGED, encoding="utf-8")
    output = tmp_path / "tagged.json"
    result = subprocess.run(
        [str(WRAPPER), str(feature), str(output)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    ir = json.loads(output.read_text(encoding="utf-8"))
    assert ir["tags"] == ["real_timer", "soak"]
    assert [scenario.get("tags") for scenario in ir["scenarios"]] == [
        ["fast"],
        ["slow", "fast"],
    ]


def test_feature_and_scenario_tags_are_bare_name_lists():
    feature = gherkin.parse_string(TAGGED)
    assert feature["tags"] == ["real_timer", "soak"]
    assert [scenario["tags"] for scenario in feature["scenarios"]] == [
        ["fast"],
        ["slow", "fast"],
    ]


def test_tags_may_sit_behind_blank_lines_and_comments():
    feature = gherkin.parse_string(
        "@one\n\n# a comment\nFeature: f\n@two\n\n# another\nScenario: s\n  Given a step\n"
    )
    assert feature["tags"] == ["one"]
    assert feature["scenarios"][0]["tags"] == ["two"]


def test_scenario_tags_are_not_inherited_from_the_feature():
    feature = gherkin.parse_string(
        "@feature_tag\nFeature: f\n  Scenario: untagged\n    Given a step\n"
    )
    assert feature["tags"] == ["feature_tag"]
    assert "tags" not in feature["scenarios"][0]


def test_untagged_ir_is_byte_identical(tmp_path):
    feature = gherkin.parse_string(UNTAGGED)
    assert feature == {
        "name": "plain",
        "scenarios": [
            {
                "name": "plain scenario",
                "steps": [{"keyword": "Given", "text": "a step"}],
                "examples": [],
            }
        ],
    }
    output = gherkin.write_json(tmp_path / "plain.json", feature)
    assert output.read_text(encoding="utf-8") == UNTAGGED_JSON


@pytest.mark.parametrize(
    ("source", "pattern"),
    [
        (
            "Feature: f\n@tag\nBackground:\n  Given a step\n",
            r"line 2: tag cannot precede Background:",
        ),
        (
            "Feature: f\n  Scenario: s\n    @tag\n    Given a step\n",
            r"line 3: tag cannot precede a step",
        ),
        (
            "Feature: f\n  Scenario Outline: s\n    Given <x>\n    @tag\n    Examples:\n      | x |\n",
            r"line 4: tag cannot precede Examples:",
        ),
        (
            "Feature: f\n  Scenario Outline: s\n    Given <x>\n  Examples:\n    @tag\n    | x |\n",
            r"line 5: tag cannot precede an examples table row",
        ),
        (
            "Feature: f\n@tag\n",
            r"line 2: tag is not followed by a feature or scenario",
        ),
        (
            "@tag\n",
            r"line 1: tag is not followed by a feature or scenario",
        ),
        (
            "Feature: f\n@tag\nfree-form narrative\n  Scenario: s\n    Given a step\n",
            r"line 2: tag is not followed by a feature or scenario",
        ),
        (
            "Feature: f\n@tag\nFeature: g\n",
            r"line 2: tag cannot precede a second feature declaration",
        ),
        (
            "Feature: f\n@\n  Scenario: s\n    Given a step\n",
            r"line 2: malformed tag '@'",
        ),
        (
            "Feature: f\n@tag words\n  Scenario: s\n    Given a step\n",
            r"line 2: malformed tag 'words'",
        ),
    ],
)
def test_rejects_a_tag_in_an_invalid_position(source, pattern):
    with pytest.raises(gherkin.GherkinParseError, match=pattern):
        gherkin.parse_string(source)
