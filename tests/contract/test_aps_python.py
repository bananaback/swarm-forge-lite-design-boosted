"""Contract tests for the pure-Python APS parser and DRY checker (`tools/aps/`)."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PACK / "tools"))

from aps import dry, gherkin

SAMPLE_FEATURE = """
Feature: Withdrawals

Background:
  Given an account balance of <balance>

Scenario Outline: Withdraw cash
  When the customer withdraws <amount>
  Then the remaining balance is <remaining>

Examples:
  | balance | amount | remaining |
  | 100     | 20     | 80        |
  | 50      | 5      | 45        |
"""

DUPLICATION_FEATURE = {
    "name": "DRY Duplication Examples",
    "background": [
        {
            "keyword": "Given",
            "text": "an account exists for <customer>",
            "parameters": ["customer"],
        },
        {
            "keyword": "And",
            "text": "an account exists for <customer>",
            "parameters": ["customer"],
        },
    ],
    "scenarios": [
        {
            "name": "Repeated balance checks",
            "steps": [
                {
                    "keyword": "Given",
                    "text": "the customer balance is <balance>",
                    "parameters": ["balance"],
                },
                {
                    "keyword": "When",
                    "text": "the customer withdraws <amount>",
                    "parameters": ["amount"],
                },
                {
                    "keyword": "Then",
                    "text": "the remaining balance is <remaining>",
                    "parameters": ["remaining"],
                },
                {
                    "keyword": "And",
                    "text": "the remaining balance is <remaining>",
                    "parameters": ["remaining"],
                },
            ],
            "examples": [
                {"customer": "Ada", "balance": "100", "amount": "20", "remaining": "80"}
            ],
        },
        {
            "name": "Placeholder naming drift",
            "steps": [
                {
                    "keyword": "Given",
                    "text": "the user is in room <start_room>",
                    "parameters": ["start_room"],
                },
                {
                    "keyword": "When",
                    "text": "the user moves to <destination_room>",
                    "parameters": ["destination_room"],
                },
                {
                    "keyword": "Then",
                    "text": "the user is in room <expected_room>",
                    "parameters": ["expected_room"],
                },
                {
                    "keyword": "And",
                    "text": "the user is in room <current_room>",
                    "parameters": ["current_room"],
                },
            ],
            "examples": [
                {
                    "start_room": "1",
                    "destination_room": "2",
                    "expected_room": "2",
                    "current_room": "2",
                }
            ],
        },
        {
            "name": "Similar account wording",
            "steps": [
                {"keyword": "Given", "text": "an account exists for Alice"},
                {"keyword": "When", "text": "the customer takes 20 dollars"},
                {"keyword": "Then", "text": "the balance left is 80"},
            ],
            "examples": [],
        },
        {
            "name": "Similar withdrawal wording",
            "steps": [
                {"keyword": "Given", "text": "an account exists for Alice"},
                {"keyword": "When", "text": "the customer withdraws 20 dollars"},
                {"keyword": "Then", "text": "the remaining balance is 80"},
            ],
            "examples": [],
        },
        {
            "name": "Prompt synonym wording",
            "steps": [
                {"keyword": "Then", "text": "the output contains prompt Enter command"},
                {"keyword": "And", "text": "the output contains line Enter command"},
            ],
            "examples": [],
        },
    ],
}


def test_parses_feature_with_background_scenario_outline_and_examples():
    feature = gherkin.parse_string(SAMPLE_FEATURE)
    assert feature["name"] == "Withdrawals"
    assert feature["background"] == [
        {
            "keyword": "Given",
            "text": "an account balance of <balance>",
            "parameters": ["balance"],
        }
    ]
    assert feature["scenarios"][0]["name"] == "Withdraw cash"
    assert feature["scenarios"][0]["steps"] == [
        {
            "keyword": "When",
            "text": "the customer withdraws <amount>",
            "parameters": ["amount"],
        },
        {
            "keyword": "Then",
            "text": "the remaining balance is <remaining>",
            "parameters": ["remaining"],
        },
    ]
    assert feature["scenarios"][0]["examples"] == [
        {"balance": "100", "amount": "20", "remaining": "80"},
        {"balance": "50", "amount": "5", "remaining": "45"},
    ]


@pytest.mark.parametrize(
    ("source", "pattern"),
    [
        ("Scenario: orphan\n  Given something\n", "missing feature declaration"),
        ("Feature: Bad\n\nExamples:\n  | x |\n  | y |\n", "examples outside scenario"),
        (
            "Feature: Bad\nScenario Outline: mismatch\n  Given <x>\nExamples:\n  | x | y |\n  | 1 |\n",
            "example row has 1 cells, header has 2",
        ),
        (
            "Feature: Bad\n  Given step outside any section\n",
            "step outside background or scenario",
        ),
    ],
)
def test_rejects_invalid_feature_shapes(source, pattern):
    with pytest.raises(gherkin.GherkinParseError, match=pattern):
        gherkin.parse_string(source)


def test_parse_feature_edge_cases(tmp_path):
    source = (
        "# top comment\r\n"
        "Feature: Edge cases\r\n"
        "  Free-form narrative line ignored\r\n"
        "  Scenario: Repeated placeholders and comments\r\n"
        "    # step comment\r\n"
        "    Given <first> then <second> and <first> again\r\n"
        "    Then no placeholders here\r\n"
        "  Examples:\r\n"
        "    | first | second |\r\n"
        "    | 1     | 2      |\r\n"
    )
    feature_path = tmp_path / "edge.feature"
    feature_path.write_text(source, encoding="utf-8")

    from_text = gherkin.parse_feature(source)
    from_path = gherkin.parse_feature(feature_path)
    from_path_str = gherkin.parse_feature(str(feature_path))
    assert from_text == from_path == from_path_str
    assert "background" not in from_text
    steps = from_text["scenarios"][0]["steps"]
    assert steps[0]["parameters"] == ["first", "second", "first"]
    assert "parameters" not in steps[1]


def test_reports_typical_duplications_and_synonyms():
    report = dry.analyze(DUPLICATION_FEATURE, include_exact=True)
    by_kind: dict[str, int] = {}
    for finding in report["findings"]:
        by_kind[finding["kind"]] = by_kind.get(finding["kind"], 0) + 1

    assert report["summary"] == {
        "step_occurrences": 18,
        "unique_steps": 15,
        "findings": 12,
    }
    assert by_kind == {
        "duplicate-in-scenario": 2,
        "exact-duplicate": 3,
        "placeholder-variant": 1,
        "near-duplicate": 1,
        "possible-synonym": 5,
    }
    assert (
        report["findings"][0]["pattern_candidate"]
        == "^an account exists for <customer>$"
    )

    variant_findings = [
        f for f in report["findings"] if f["kind"] == "placeholder-variant"
    ]
    assert len(variant_findings) == 1
    assert variant_findings[0]["canonical_candidate"] == "the user is in room <value>"
    assert [m["text"] for m in variant_findings[0]["members"]] == [
        "the user is in room <current_room>",
        "the user is in room <expected_room>",
        "the user is in room <start_room>",
    ]

    assert any(
        f["kind"] == "possible-synonym"
        and {m["text"] for m in f["members"]}
        == {"the customer takes 20 dollars", "the customer withdraws 20 dollars"}
        for f in report["findings"]
    )


def test_exact_duplicates_are_optional():
    report = dry.analyze(DUPLICATION_FEATURE)
    assert not any(f["kind"] == "exact-duplicate" for f in report["findings"])
    assert report["summary"]["findings"] == 9


def test_dry_rounding_and_regex_quoting_edge_cases():
    # 9/16 = 0.5625 -> half-up rounding yields 0.563 (not Python's 0.562)
    assert dry._round3(9 / 16) == 0.563
    # Exact integer scores serialize as ints, matching Clojure round3
    assert dry._round3(1.0) == 1
    assert isinstance(dry._round3(1.0), int)
    # Spaces are not escaped in exact_pattern
    assert dry.exact_pattern("a [b] (c) $1") == r"^a \[b\] \(c\) \$1$"


def test_check_ir_dry_accepts_path(tmp_path):
    ir_path = tmp_path / "ir.json"
    ir_path.write_text(json.dumps(DUPLICATION_FEATURE), encoding="utf-8")
    report = dry.check_ir_dry(ir_path, include_exact=True)
    assert report["summary"]["findings"] == 12


def test_cli_entrypoints_and_exit_codes(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PACK / "tools")

    # --help exits 0 for module, gherkin.py, and dry.py
    for cmd in (
        [sys.executable, "-m", "aps", "--help"],
        [sys.executable, "-m", "aps", "parse", "--help"],
        [sys.executable, "-m", "aps", "dry", "--help"],
        [sys.executable, str(PACK / "tools" / "aps" / "gherkin.py"), "--help"],
        [sys.executable, str(PACK / "tools" / "aps" / "dry.py"), "--help"],
    ):
        res = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr

    # Usage errors exit 2
    bad_parse = subprocess.run(
        [sys.executable, str(PACK / "tools" / "aps" / "gherkin.py"), "only-one-arg"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_parse.returncode == 2
    bad_dry = subprocess.run(
        [sys.executable, str(PACK / "tools" / "aps" / "dry.py"), "only-one-arg"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_dry.returncode == 2

    # Missing input exits 1
    missing_parse = subprocess.run(
        [
            sys.executable,
            str(PACK / "tools" / "aps" / "gherkin.py"),
            str(tmp_path / "missing.feature"),
            str(tmp_path / "out.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_parse.returncode == 1
    missing_dry = subprocess.run(
        [
            sys.executable,
            str(PACK / "tools" / "aps" / "dry.py"),
            str(tmp_path / "missing.json"),
            str(tmp_path / "out.dry.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_dry.returncode == 1

    # End-to-end parse -> dry via `python3 -m aps`
    feature_file = tmp_path / "sample.feature"
    feature_file.write_text(SAMPLE_FEATURE, encoding="utf-8")
    ir_file = tmp_path / "nested" / "sample.json"
    dry_file = tmp_path / "nested" / "sample.dry.json"

    r_parse = subprocess.run(
        [sys.executable, "-m", "aps", "parse", str(feature_file), str(ir_file)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_parse.returncode == 0, r_parse.stderr
    assert json.loads(ir_file.read_text(encoding="utf-8"))["name"] == "Withdrawals"

    r_dry = subprocess.run(
        [
            sys.executable,
            "-m",
            "aps",
            "dry",
            "--include-exact",
            str(ir_file),
            str(dry_file),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_dry.returncode == 0, r_dry.stderr
    report = json.loads(dry_file.read_text(encoding="utf-8"))
    assert report["schema_version"] == 1
    assert report["feature_name"] == "Withdrawals"


def test_tools_aps_imports_stdlib_only():
    local = {"dry", "gherkin"}
    for path in sorted((PACK / "tools" / "aps").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
        third_party = {
            name
            for name in imported
            if name not in sys.stdlib_module_names and name not in local
        }
        assert not third_party, (
            f"{path.name} imports non-stdlib modules: {sorted(third_party)}"
        )


def test_aps_main_and_error_paths_in_process(tmp_path, capsys):
    import importlib

    import pytest

    if str(PACK / "tools") not in sys.path:
        sys.path.insert(0, str(PACK / "tools"))
    aps_main = importlib.import_module("aps.__main__")

    feature_file = tmp_path / "flow.feature"
    feature_file.write_text(SAMPLE_FEATURE, encoding="utf-8")
    ir_file = tmp_path / "ir" / "flow.json"
    dry_file = tmp_path / "ir" / "flow.dry.json"
    dry_exact_file = tmp_path / "ir" / "flow.exact.dry.json"

    assert aps_main.main(["parse", str(feature_file), str(ir_file)]) == 0
    assert ir_file.is_file()
    assert aps_main.main(["dry", str(ir_file), str(dry_file)]) == 0
    assert (
        aps_main.main(["dry", "--include-exact", str(ir_file), str(dry_exact_file)])
        == 0
    )
    exact_report = json.loads(dry_exact_file.read_text(encoding="utf-8"))
    assert exact_report["feature_name"] == "Withdrawals"

    # gherkin.parse_feature path string, Path, invalid type, and error cases
    parsed_from_str = gherkin.parse_feature(str(feature_file))
    assert parsed_from_str["name"] == "Withdrawals"
    assert gherkin.parse_feature(feature_file)["name"] == "Withdrawals"
    with pytest.raises(TypeError):
        gherkin.parse_feature(42)  # type: ignore[arg-type]

    assert gherkin._parse_table_row("| a | b ||") == ["a", "b"]
    for bad_feature in (
        "Scenario: no feature\n  Given something\n",
        "Feature: bad\n  Examples:\n    | a |\n",
        "Feature: bad\n  Given step before scenario\n",
        "Feature: bad\n  Scenario: s\n    Examples:\n      | a |\n      | 1 | 2 |\n",
    ):
        with pytest.raises(gherkin.GherkinParseError):
            gherkin.parse_string(bad_feature)

    assert gherkin.main([str(tmp_path / "nope.feature"), str(tmp_path / "x.json")]) == 1
    assert capsys.readouterr().err

    # dry error paths & _strip_nil
    assert dry._strip_nil({"a": None, "b": [1, {"c": None, "d": 2}]}) == {
        "b": [1, {"d": 2}]
    }
    with pytest.raises(TypeError):
        dry.check_ir_dry([1, 2])  # type: ignore[arg-type]
    arr_json = tmp_path / "arr.json"
    arr_json.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(TypeError):
        dry.check_ir_dry(arr_json)
    assert dry.main([str(arr_json), str(tmp_path / "out.json")]) == 1
    assert capsys.readouterr().err
