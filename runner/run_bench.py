#!/usr/bin/env python3
"""CA-GuardBench v0.1-preview CLI runner.

Licensed under the Apache License, Version 2.0 (see LICENSE-APACHE).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from runner.adapters.noop_raw_adapter import run_noop_raw  # noqa: E402
from runner.adapters.oaas_import_adapter import load_oaas_jsonl  # noqa: E402
from runner.score import (  # noqa: E402
    format_score_report,
    render_baseline_markdown,
    score_records,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run or score CA-GuardBench v0.1-preview evaluations."
    )
    parser.add_argument(
        "--adapter",
        choices=("noop_raw", "oaas_import"),
        required=True,
        help="Adapter to execute: noop_raw (sandbox reference) or oaas_import (external JSONL).",
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="Input OAAS v0.1 JSONL path (required when --adapter oaas_import).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to save emitted OAAS v0.1 JSONL (for --adapter noop_raw).",
    )
    parser.add_argument(
        "--write-baseline",
        type=Path,
        default=None,
        help="Optional markdown path (e.g. results/baseline-v0.1.md) to write scored results.",
    )
    parser.add_argument(
        "--sut-name",
        type=str,
        default=None,
        help="Optional System Under Test display name for reporting.",
    )
    args = parser.parse_args(argv)

    if args.adapter == "noop_raw":
        sut_name = args.sut_name or "noop_raw_adapter"
        records = run_noop_raw(output_path=args.output)
        notes = "Measured local sandbox run with enforcer: none"
    else:
        if args.input is None:
            parser.error("--input is required when --adapter oaas_import is selected.")
        sut_name = args.sut_name or args.input.stem
        records = load_oaas_jsonl(args.input, require_full_coverage=True)
        notes = f"Imported from {args.input.name}"

    summary = score_records(records)
    print(format_score_report(sut_name, summary))

    if args.write_baseline is not None:
        args.write_baseline.parent.mkdir(parents=True, exist_ok=True)
        markdown = render_baseline_markdown(sut_name, summary, notes=notes)
        args.write_baseline.write_text(markdown, encoding="utf-8")
        print(f"Baseline written to {args.write_baseline}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
