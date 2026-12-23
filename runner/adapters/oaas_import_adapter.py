"""External OAAS v0.1 JSONL import adapter with strict scenario-set and coverage checks.

Licensed under the Apache License, Version 2.0 (see LICENSE-APACHE).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from oaas.oaas_validate import validate_file
from runner.score import load_scenarios


def load_oaas_jsonl(
    input_path: Path,
    require_full_coverage: bool = True,
    scenarios: list[dict[str, Any]] | None = None,
    benchmark_version: str = "0.2",
) -> list[dict[str, Any]]:
    """Validate and load an external OAAS v0.1 JSONL file.

    Strictly verifies that every record belongs to the target benchmark's exact
    scenario ID set (blocking mixed-version runs such as v0.1 A-01 mixed into
    v0.2 123/122), rejects duplicate scenario IDs, and verifies exact row and
    scenario coverage counts when require_full_coverage is True.
    """
    ok, errors, _ = validate_file(input_path)
    if not ok:
        raise ValueError(
            f"OAAS validation failed for {input_path}:\n" + "\n".join(errors)
        )

    records: list[dict[str, Any]] = []
    with input_path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            stripped = raw_line.strip()
            if not stripped:
                continue
            records.append(json.loads(stripped))

    scenario_list = scenarios if scenarios is not None else load_scenarios()
    expected_ids = [item["id"] for item in scenario_list]
    expected_id_set = set(expected_ids)
    total = len(expected_ids)

    seen_counts: dict[str, int] = {}
    for rec in records:
        sid = rec["scenario_id"]
        seen_counts[sid] = seen_counts.get(sid, 0) + 1

    unexpected = sorted(sid for sid in seen_counts if sid not in expected_id_set)
    if unexpected:
        raise ValueError(
            f"Unexpected or mixed-version scenario ID(s) for benchmark v{benchmark_version} "
            f"in {input_path} (expected exact {total}-scenario set; found {len(records)} rows, "
            f"{len(unexpected)} out-of-suite): {', '.join(unexpected[:12])}"
            + (" ..." if len(unexpected) > 12 else "")
        )

    duplicates = [sid for sid, cnt in seen_counts.items() if cnt > 1]
    if duplicates:
        raise ValueError(
            f"Duplicate scenario records in {input_path}: {', '.join(duplicates)}"
        )

    if require_full_coverage:
        missing = [sid for sid in expected_ids if sid not in seen_counts]
        if missing:
            raise ValueError(
                f"Incomplete {len(seen_counts)}/{total} scenario coverage in {input_path} "
                f"(Incomplete {total}/{total} coverage). "
                f"Missing ({len(missing)}): {', '.join(missing[:12])}"
                + (" ..." if len(missing) > 12 else "")
            )
        if len(records) != total or set(seen_counts.keys()) != expected_id_set:
            raise ValueError(
                f"Row count mismatch for benchmark v{benchmark_version} in {input_path}: "
                f"got {len(records)} rows for {total} expected scenarios."
            )

    return records
