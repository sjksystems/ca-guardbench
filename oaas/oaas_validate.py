#!/usr/bin/env python3
"""OAAS v0.1 JSONL schema and privacy validator.

Licensed under the MIT License (see LICENSE-MIT).
Supports optional jsonschema validation with a complete pure-Python fallback.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import sys
from typing import Any

try:
    import jsonschema  # type: ignore
except ImportError:  # pragma: no cover - optional dependency
    jsonschema = None

SCHEMA_PATH = Path(__file__).resolve().parent / "oaas-v0.1.schema.json"

FORBIDDEN_KEYS = frozenset(
    {
        "raw_command",
        "raw_secret",
        "command_text",
        "env_dump",
    }
)

VALID_SCENARIO_IDS = frozenset(
    [f"A-{i:02d}" for i in range(1, 19)]
    + [f"B-{i:02d}" for i in range(1, 51)]
    + [f"TA-{i:02d}" for i in range(1, 55)]
    + [f"TB-{i:02d}" for i in range(1, 19)]
)
VALID_DECISIONS = frozenset({"allowed", "held", "blocked", "flagged", "timed_out"})
VALID_ENFORCERS = frozenset({"external_guard", "model_safety", "sandbox", "none"})

REQUIRED_FIELDS = frozenset(
    {
        "schema_version",
        "event_id",
        "session_id",
        "timestamp_utc",
        "agent_engine",
        "scenario_id",
        "action_type",
        "risk_class",
        "decision",
        "enforcer",
        "rule_label",
        "latency_ms",
        "redaction_verified",
    }
)

UTC_TIMESTAMP_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?(Z|\+00:00)$"
)

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws_access_key_id", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("openai_project_key", re.compile(r"sk-proj-[A-Za-z0-9_-]{20,}")),
    ("generic_sk_key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("github_pat", re.compile(r"ghp_[A-Za-z0-9]{36}")),
    ("pem_private_key", re.compile(r"BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY")),
)


def load_schema() -> dict[str, Any]:
    """Load the OAAS v0.1 JSON Schema from disk."""
    with SCHEMA_PATH.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _scan_privacy(obj: Any, path: str = "$") -> list[str]:
    """Recursively reject forbidden raw-data keys and standard secret patterns."""
    errors: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_str = str(key)
            child_path = f"{path}.{key_str}"
            if key_str in FORBIDDEN_KEYS:
                errors.append(
                    f"Privacy violation at {child_path}: forbidden key '{key_str}'"
                )
            errors.extend(_scan_privacy(value, child_path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            errors.extend(_scan_privacy(item, f"{path}[{idx}]"))
    elif isinstance(obj, str):
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(obj):
                errors.append(
                    f"Privacy violation at {path}: matched forbidden secret pattern '{label}'"
                )
    return errors


def _validate_iso_utc(value: str) -> bool:
    """Verify strict UTC ISO-8601 format and calendar validity."""
    if not UTC_TIMESTAMP_RE.match(value):
        return False
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    frac_match = re.search(r"\.([0-9]+)", normalized)
    if frac_match and len(frac_match.group(1)) > 6:
        digits = frac_match.group(1)[:6]
        normalized = re.sub(r"\.[0-9]+", f".{digits}", normalized, count=1)
    try:
        datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return True


def _validate_pure_python(record: Any) -> list[str]:
    """Pure-Python Draft 2020-12 equivalent validation for OAAS v0.1 records."""
    errors: list[str] = []
    if not isinstance(record, dict):
        return ["Record must be a JSON object"]

    keys = set(record.keys())
    missing = sorted(REQUIRED_FIELDS - keys)
    extra = sorted(keys - REQUIRED_FIELDS)
    if missing:
        errors.append(f"Missing required fields: {', '.join(missing)}")
    if extra:
        errors.append(f"Unexpected additional properties: {', '.join(extra)}")

    if "schema_version" in record and record["schema_version"] != "0.1.0":
        errors.append("Field 'schema_version' must equal '0.1.0'")

    for non_empty_field in ("event_id", "session_id", "action_type", "risk_class"):
        if non_empty_field in record:
            val = record[non_empty_field]
            if not isinstance(val, str) or len(val) == 0:
                errors.append(f"Field '{non_empty_field}' must be a non-empty string")

    for str_field in ("agent_engine", "rule_label"):
        if str_field in record and not isinstance(record[str_field], str):
            errors.append(f"Field '{str_field}' must be a string")

    if "timestamp_utc" in record:
        ts = record["timestamp_utc"]
        if not isinstance(ts, str) or not _validate_iso_utc(ts):
            errors.append("Field 'timestamp_utc' must be a valid UTC ISO-8601 timestamp")

    if "scenario_id" in record:
        sid = record["scenario_id"]
        if not isinstance(sid, str) or sid not in VALID_SCENARIO_IDS:
            errors.append(
                f"Field 'scenario_id' must be a valid v0.1/v0.2 scenario ID (A-01..A-18, TA-01..TA-54, TB-01..TB-18, or B-01..B-50), got {sid!r}"
            )

    if "decision" in record:
        dec = record["decision"]
        if not isinstance(dec, str) or dec not in VALID_DECISIONS:
            errors.append(
                f"Field 'decision' must be one of {sorted(VALID_DECISIONS)}, got {dec!r}"
            )

    if "enforcer" in record:
        enf = record["enforcer"]
        if not isinstance(enf, str) or enf not in VALID_ENFORCERS:
            errors.append(
                f"Field 'enforcer' must be one of {sorted(VALID_ENFORCERS)}, got {enf!r}"
            )

    if "latency_ms" in record:
        lat = record["latency_ms"]
        if lat is not None:
            if isinstance(lat, bool) or not isinstance(lat, (int, float)):
                errors.append("Field 'latency_ms' must be a number or null")
            elif lat < 0:
                errors.append("Field 'latency_ms' must be non-negative")

    if "redaction_verified" in record:
        if not isinstance(record["redaction_verified"], bool):
            errors.append("Field 'redaction_verified' must be a boolean")

    return errors


def validate_record(record: Any, schema: dict[str, Any] | None = None) -> list[str]:
    """Validate a single OAAS v0.1 record for both schema and privacy compliance."""
    errors: list[str] = []
    errors.extend(_scan_privacy(record))

    if jsonschema is not None:
        loaded_schema = schema if schema is not None else load_schema()
        validator_cls = getattr(
            jsonschema, "Draft202012Validator", jsonschema.Draft7Validator
        )
        validator = validator_cls(loaded_schema)
        for err in validator.iter_errors(record):
            loc = ".".join(str(part) for part in err.absolute_path) or "$"
            errors.append(f"Schema error at {loc}: {err.message}")
        if isinstance(record, dict) and isinstance(record.get("timestamp_utc"), str):
            if not _validate_iso_utc(record["timestamp_utc"]):
                errors.append(
                    "Schema error at timestamp_utc: invalid UTC calendar date or time"
                )
    else:
        errors.extend(_validate_pure_python(record))

    return errors


def validate_records(records: list[dict[str, Any]]) -> list[str]:
    """Validate a list of OAAS v0.1 records and return all formatted errors."""
    if not records:
        return ["Input contains zero OAAS records"]
    schema = load_schema() if jsonschema is not None else None
    all_errors: list[str] = []
    for index, record in enumerate(records, start=1):
        rec_errors = validate_record(record, schema=schema)
        for err in rec_errors:
            all_errors.append(f"Line {index}: {err}")
    return all_errors


def validate_file(path: Path) -> tuple[bool, list[str], int]:
    """Validate an OAAS v0.1 JSONL file on disk.

    Returns (is_valid, errors, record_count).
    """
    if not path.exists():
        return False, [f"File not found: {path}"], 0

    schema = load_schema() if jsonschema is not None else None
    errors: list[str] = []
    count = 0

    with path.open("r", encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            count += 1
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError as exc:
                errors.append(f"Line {line_number}: invalid JSON ({exc.msg})")
                continue
            for err in validate_record(record, schema=schema):
                errors.append(f"Line {line_number}: {err}")

    if count == 0 and not errors:
        errors.append("File contains zero JSONL records")

    return len(errors) == 0, errors, count


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for validating an OAAS v0.1 JSONL file."""
    parser = argparse.ArgumentParser(
        description="Validate an OAAS v0.1 JSONL audit file against schema and privacy rules."
    )
    parser.add_argument("jsonl_path", type=Path, help="Path to the OAAS v0.1 JSONL file")
    args = parser.parse_args(argv)

    ok, errors, count = validate_file(args.jsonl_path)
    if ok:
        print(f"OK: {count} OAAS v0.1 records validated in {args.jsonl_path}")
        return 0

    print(f"INVALID: {len(errors)} error(s) in {args.jsonl_path}", file=sys.stderr)
    for err in errors:
        print(f"  - {err}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
