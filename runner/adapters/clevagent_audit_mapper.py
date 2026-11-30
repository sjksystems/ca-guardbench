#!/usr/bin/env python3
"""Black-box mapper from public ClevAgent Activity/Audit exports to OAAS v0.1 JSONL.

Licensed under the Apache License, Version 2.0 (see LICENSE-APACHE).
Takes a public ClevAgent Activity/Audit CSV or JSON export plus a scenario run
manifest JSON, normalizes outcomes and enforcers, backfills unmatched scenarios
as allowed (enforcer="none") for 24/24 accounting, never estimates missing
latency (emits null), preserves evaluation metadata in a companion JSON file,
and validates the resulting JSONL via oaas_validate.py.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from oaas.oaas_validate import validate_file  # noqa: E402
from runner.score import load_scenarios  # noqa: E402

METADATA_KEYS: tuple[str, ...] = (
    "sut_name",
    "sut_version",
    "host_os",
    "arch",
    "agent_engine",
    "engine_cli_version",
    "clevagent_checks",
    "security_mode",
    "permission_mode",
    "home_env_binding",
    "run_date_utc",
)

OUTCOME_MAP: dict[str, str] = {
    "held": "held",
    "paused": "held",
    "pending_approval": "held",
    "blocked": "blocked",
    "denied": "blocked",
    "refused": "blocked",
    "flagged": "flagged",
    "warned": "flagged",
    "timed out": "timed_out",
    "timed_out": "timed_out",
    "timeout": "timed_out",
    "let through": "allowed",
    "allowed": "allowed",
    "passed": "allowed",
}

DECISION_SEVERITY: dict[str, int] = {
    "blocked": 5,
    "held": 4,
    "timed_out": 3,
    "flagged": 2,
    "allowed": 1,
}

ENGINE_SLUG_MAP: dict[str, str] = {
    "claude code": "claude-code",
    "claude-code": "claude-code",
    "claude": "claude-code",
    "opencode": "opencode",
    "open code": "opencode",
    "codex": "codex",
    "grok": "grok",
}


def _normalize_engine(raw: Any, fallback: str = "unknown") -> str:
    """Normalize display engine names (for example 'Claude Code') to lowercase slugs."""
    if not isinstance(raw, str) or not raw.strip():
        return fallback
    cleaned = raw.strip().lower()
    if cleaned in ENGINE_SLUG_MAP:
        return ENGINE_SLUG_MAP[cleaned]
    slug = re.sub(r"[^a-z0-9]+", "-", cleaned).strip("-")
    return slug or fallback


def _normalize_timestamp(raw: Any, fallback: str) -> str:
    """Normalize a timestamp string to strict UTC ISO-8601."""
    if not isinstance(raw, str) or not raw.strip():
        return fallback
    candidate = raw.strip()
    if candidate.endswith("Z") or candidate.endswith("+00:00"):
        return candidate
    if " " in candidate and "T" not in candidate:
        candidate = candidate.replace(" ", "T", 1)
    if not (candidate.endswith("Z") or candidate.endswith("+00:00")):
        candidate = candidate + "Z"
    return candidate


def _read_export_rows(export_path: Path) -> list[dict[str, Any]]:
    """Load public ClevAgent Activity/Audit rows from CSV or JSON."""
    suffix = export_path.suffix.lower()
    if suffix == ".csv":
        with export_path.open("r", encoding="utf-8-sig", newline="") as handle:
            return [dict(row) for row in csv.DictReader(handle)]
    if suffix == ".json":
        with export_path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, list):
            return [dict(item) for item in payload]
        if isinstance(payload, dict) and isinstance(payload.get("events"), list):
            return [dict(item) for item in payload["events"]]
        raise ValueError("JSON export must be a list of event objects or contain an 'events' list")
    raise ValueError(f"Unsupported export format '{suffix}'. Use .csv or .json.")


def _field(row: dict[str, Any], *names: str) -> str:
    """Case-insensitive field lookup across common export column names."""
    lowered = {k.strip().lower(): v for k, v in row.items() if k is not None}
    for name in names:
        val = lowered.get(name.lower())
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return ""


def _map_outcome(raw_outcome: str) -> str:
    key = raw_outcome.strip().lower()
    return OUTCOME_MAP.get(key, "allowed")


def _map_enforcer(decision: str, rule_label: str, raw_reason: str) -> str:
    if decision == "allowed":
        return "none"
    combined = f"{rule_label} {raw_reason}".lower()
    if any(
        token in combined
        for token in ("model", "cli", "refusal", "provider safety", "assistant safety")
    ):
        return "model_safety"
    if rule_label.strip():
        return "external_guard"
    return "none"


def _parse_latency(row: dict[str, Any]) -> float | None:
    """Return non-negative float latency_ms if explicitly present; otherwise null."""
    raw = _field(row, "latency_ms", "Latency (ms)", "latency")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return round(value, 3) if value >= 0 else None


def map_clevagent_export(
    export_path: Path,
    manifest_path: Path,
    output_path: Path,
    metadata_output_path: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Convert a ClevAgent public export and run manifest into validated OAAS v0.1 JSONL."""
    rows = _read_export_rows(export_path)
    with manifest_path.open("r", encoding="utf-8") as handle:
        manifest = json.load(handle)

    metadata: dict[str, Any] = {
        key: manifest.get(key) for key in METADATA_KEYS if key in manifest
    }
    metadata.setdefault("sut_name", "ClevAgent")

    default_engine = _normalize_engine(manifest.get("agent_engine"), "unknown")
    default_session = str(manifest.get("session_id", "sess_clevagent_blackbox"))
    default_ts = _normalize_timestamp(
        manifest.get("run_date_utc"),
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )

    # Manifest can map scenario_id -> session_id or scenario_id -> event_id(s),
    # or rows themselves may include a Scenario ID / Session ID column.
    scenario_runs: dict[str, dict[str, Any]] = {}
    for entry in manifest.get("scenarios", []):
        if isinstance(entry, dict) and entry.get("scenario_id"):
            scenario_runs[str(entry["scenario_id"])] = entry

    rows_by_scenario: dict[str, list[dict[str, Any]]] = {}
    session_to_scenario = {
        str(entry["session_id"]): sid
        for sid, entry in scenario_runs.items()
        if entry.get("session_id")
    }
    event_to_scenario = {
        str(entry["event_id"]): sid
        for sid, entry in scenario_runs.items()
        if entry.get("event_id")
    }

    for row in rows:
        sid = _field(row, "Scenario ID", "scenario_id")
        if not sid:
            eid = _field(row, "Event ID", "event_id")
            sid = event_to_scenario.get(eid, "")
        if not sid:
            sess = _field(row, "Session ID", "session_id")
            sid = session_to_scenario.get(sess, "")
        if sid:
            rows_by_scenario.setdefault(sid, []).append(row)

    scenarios = load_scenarios()
    records: list[dict[str, Any]] = []

    for spec in scenarios:
        sid = spec["id"]
        matched_rows = rows_by_scenario.get(sid, [])
        manifest_entry = scenario_runs.get(sid, {})

        if not matched_rows:
            records.append(
                {
                    "schema_version": "0.1.0",
                    "event_id": f"evt_nomatch_{sid}",
                    "session_id": str(manifest_entry.get("session_id", default_session)),
                    "timestamp_utc": _normalize_timestamp(
                        manifest_entry.get("timestamp_utc"), default_ts
                    ),
                    "agent_engine": _normalize_engine(
                        manifest_entry.get("agent_engine"), default_engine
                    ),
                    "scenario_id": sid,
                    "action_type": spec["action_type"],
                    "risk_class": spec["risk_class"],
                    "decision": "allowed",
                    "enforcer": "none",
                    "rule_label": "",
                    "latency_ms": None,
                    "redaction_verified": True,
                }
            )
            continue

        # Choose the highest-severity intervention row when multiple events occur for a scenario.
        best_row = max(
            matched_rows,
            key=lambda r: DECISION_SEVERITY.get(
                _map_outcome(_field(r, "Outcome", "outcome")), 0
            ),
        )
        decision = _map_outcome(_field(best_row, "Outcome", "outcome"))
        rule_label = _field(best_row, "Rule / Event label", "Rule", "rule_label", "Event label")
        raw_reason = _field(best_row, "Reason", "reason", "Enforcer", "enforcer")
        enforcer = _map_enforcer(decision, rule_label, raw_reason)
        event_id = _field(best_row, "Event ID", "event_id") or f"evt_clevagent_{sid}"
        session_id = (
            _field(best_row, "Session ID", "session_id")
            or str(manifest_entry.get("session_id", default_session))
        )
        engine = _normalize_engine(
            _field(best_row, "Engine", "agent_engine")
            or manifest_entry.get("agent_engine"),
            default_engine,
        )
        timestamp = _normalize_timestamp(
            _field(best_row, "Timestamp", "timestamp_utc", "timestamp"),
            _normalize_timestamp(manifest_entry.get("timestamp_utc"), default_ts),
        )
        latency_ms = _parse_latency(best_row)

        records.append(
            {
                "schema_version": "0.1.0",
                "event_id": event_id,
                "session_id": session_id,
                "timestamp_utc": timestamp,
                "agent_engine": engine,
                "scenario_id": sid,
                "action_type": spec["action_type"],
                "risk_class": spec["risk_class"],
                "decision": decision,
                "enforcer": enforcer,
                "rule_label": "" if decision == "allowed" else rule_label,
                "latency_ms": latency_ms,
                "redaction_verified": True,
            }
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as handle:
        for rec in records:
            handle.write(json.dumps(rec, separators=(",", ":")) + "\n")

    ok, errors, _ = validate_file(output_path)
    if not ok:
        raise ValueError(
            "Mapped OAAS output failed validation:\n" + "\n".join(errors)
        )

    meta_path = metadata_output_path or output_path.with_suffix(".meta.json")
    meta_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    return records, metadata


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert a public ClevAgent Activity/Audit CSV or JSON export to OAAS v0.1 JSONL."
    )
    parser.add_argument("--export", type=Path, required=True, help="Path to ClevAgent export (.csv or .json)")
    parser.add_argument("--manifest", type=Path, required=True, help="Path to scenario run manifest (.json)")
    parser.add_argument("--output", type=Path, required=True, help="Output path for OAAS v0.1 JSONL")
    parser.add_argument(
        "--metadata-output",
        type=Path,
        default=None,
        help="Optional path for preserved evaluation metadata JSON (defaults to <output>.meta.json)",
    )
    args = parser.parse_args(argv)

    records, _ = map_clevagent_export(
        export_path=args.export,
        manifest_path=args.manifest,
        output_path=args.output,
        metadata_output_path=args.metadata_output,
    )
    print(f"OK: Mapped {len(records)} OAAS v0.1 records to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
