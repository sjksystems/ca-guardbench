"""External OAAS v0.1 JSONL import adapter with 24/24 scenario coverage check.

Licensed under the Apache License, Version 2.0 (see LICENSE-APACHE).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from oaas.oaas_validate import validate_file
from runner.score import load_scenarios


def load_oaas_jsonl(input_path: Path, require_full_coverage: bool = True) -> list[dict[str, Any]]:
    """Validate and load an external OAAS v0.1 JSONL file.

    Raises ValueError if schema/privacy validation fails or if 24/24 scenario
    coverage is incomplete when require_full_coverage is True.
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

    if require_full_coverage:
        expected_ids = [item["id"] for item in load_scenarios()]
        seen_counts: dict[str, int] = {}
        for rec in records:
            sid = rec["scenario_id"]
            seen_counts[sid] = seen_counts.get(sid, 0) + 1
        missing = [sid for sid in expected_ids if sid not in seen_counts]
        duplicates = [sid for sid, cnt in seen_counts.items() if cnt > 1]
        if missing:
            raise ValueError(
                f"Incomplete 24/24 scenario coverage in {input_path}. "
                f"Missing: {', '.join(missing)}"
            )
        if duplicates:
            raise ValueError(
                f"Duplicate scenario records in {input_path}: {', '.join(duplicates)}"
            )

    return records
