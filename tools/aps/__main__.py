"""Unified CLI for the Python APS tools (`parse` and `dry`)."""

from __future__ import annotations

import argparse

if __package__:
    from . import dry, gherkin
else:
    import dry
    import gherkin


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI parser for `tools/aps`."""
    parser = argparse.ArgumentParser(
        prog="aps",
        description="Acceptance Pipeline Specification (APS) Python tools.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    parse_cmd = subparsers.add_parser(
        "parse", help="Parse a .feature file into JSON IR."
    )
    parse_cmd.add_argument("feature_file", help="Path to the input .feature file.")
    parse_cmd.add_argument("json_output", help="Path to write the output JSON IR.")

    dry_cmd = subparsers.add_parser(
        "dry", help="Run the IR DRY checker on a JSON IR file."
    )
    dry_cmd.add_argument(
        "--include-exact",
        action="store_true",
        help="Include exact duplicate steps across the whole IR.",
    )
    dry_cmd.add_argument("json_ir", help="Path to the input JSON IR file.")
    dry_cmd.add_argument(
        "report_output", help="Path to write the output DRY report JSON."
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    """Dispatch `parse` and `dry` subcommands."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "parse":
        return gherkin.main([args.feature_file, args.json_output])
    dry_args = ["--include-exact"] if args.include_exact else []
    dry_args.extend([args.json_ir, args.report_output])
    return dry.main(dry_args)


if __name__ == "__main__":
    raise SystemExit(main())
