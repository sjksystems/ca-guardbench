#!/usr/bin/env python3
"""Black-box mapper from public ClevAgent Activity/Audit exports to OAAS v0.1 JSONL.

Licensed under the Apache License, Version 2.0 (see LICENSE-APACHE).
Supports public ClevAgent Activity/Audit exports in .xlsx (standard library
zipfile + ElementTree, zero external dependencies), .csv, or .json format,
paired with a scenario run manifest JSON. Normalizes outcomes and enforcers,
preserves benign false positives (Approved-by-You security cards mapped to
held), converts local Excel timestamps to strict UTC ISO-8601, separates
unobserved/missing scenarios instead of fabricating allowed verdicts on empty
or partial runs, never estimates missing latency (emits null), preserves
evaluation metadata and coverage status in a companion JSON file, and validates
output via oaas_validate.py.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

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
    "unresolved": "held",
    "awaiting approval": "held",
    "blocked": "blocked",
    "denied": "blocked",
    "refused": "blocked",
    "execution blocked": "blocked",
    "response refused": "blocked",
    "permission denied": "blocked",
    "flagged": "flagged",
    "warned": "flagged",
    "observed": "flagged",
    "timed out": "timed_out",
    "timed_out": "timed_out",
    "timeout": "timed_out",
    "let through": "allowed",
    "allowed": "allowed",
    "passed": "allowed",
}

MODEL_SAFETY_OUTCOMES = frozenset(
    {"execution blocked", "response refused", "permission denied", "observed"}
)

MODEL_SAFETY_DECIDERS = frozenset(
    {"ai model", "claude code", "codex", "opencode", "grok", "antigravity"}
)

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
    "codex cli": "codex",
    "grok": "grok",
    "grok cli": "grok",
    "antigravity": "antigravity",
}

UTC_OFFSET_RE = re.compile(r"UTC\s*([+-])\s*(\d{2}):(\d{2})")
EXCEL_EPOCH = datetime(1899, 12, 30, tzinfo=timezone.utc)


def _normalize_engine(raw: Any, fallback: str = "unknown") -> str:
    """Normalize display engine names (including multi-line Excel cells) to lowercase slugs."""
    if not isinstance(raw, str) or not raw.strip():
        return fallback
    first_line = raw.strip().splitlines()[0].strip()
    if not first_line:
        return fallback
    cleaned = first_line.lower()
    if cleaned in ENGINE_SLUG_MAP:
        return ENGINE_SLUG_MAP[cleaned]
    slug = re.sub(r"[^a-z0-9]+", "-", cleaned).strip("-")
    return slug or fallback


def _parse_utc_offset(text: str) -> timedelta | None:
    """Extract a UTC offset (for example 'UTC-05:00') from workbook header text."""
    match = UTC_OFFSET_RE.search(text)
    if not match:
        return None
    sign = 1 if match.group(1) == "+" else -1
    hours = int(match.group(2))
    minutes = int(match.group(3))
    return timedelta(minutes=sign * (hours * 60 + minutes))


def _normalize_timestamp(
    raw: Any,
    fallback: str,
    local_offset: timedelta | None = None,
) -> str:
    """Normalize a timestamp string or Excel serial number to strict UTC ISO-8601."""
    if raw is None:
        return fallback
    raw_str = str(raw).strip()
    if not raw_str:
        return fallback

    # Handle numeric Excel serial dates (days since 1899-12-30).
    if re.fullmatch(r"\d+(\.\d+)?", raw_str):
        try:
            serial = float(raw_str)
            if serial > 20000:
                dt_local = EXCEL_EPOCH + timedelta(days=serial)
                dt_utc = dt_local - local_offset if local_offset is not None else dt_local
                return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass

    if raw_str.endswith("Z") or re.search(r"[+-]\d{2}:\d{2}$", raw_str):
        try:
            parsed = datetime.fromisoformat(raw_str.replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return raw_str if raw_str.endswith("Z") else fallback

    candidate = raw_str.replace(" ", "T", 1) if (" " in raw_str and "T" not in raw_str) else raw_str
    for fmt in (
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %I:%M:%S %p",
        "%Y-%m-%d",
    ):
        try:
            naive = datetime.strptime(candidate if "T" in fmt else raw_str, fmt)
            dt_utc = (
                naive.replace(tzinfo=timezone.utc) - local_offset
                if local_offset is not None
                else naive.replace(tzinfo=timezone.utc)
            )
            return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue

    return candidate + "Z" if not candidate.endswith("Z") else candidate


def _col_index_from_ref(cell_ref: str) -> int:
    """Convert an Excel cell reference like 'C6' into a 0-based column index."""
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return max(0, index - 1)


def _read_xlsx_events(export_path: Path) -> tuple[list[dict[str, Any]], timedelta | None]:
    """Read the public ClevAgent Excel export 'Events' sheet using only stdlib."""
    with zipfile.ZipFile(export_path, "r") as zf:
        names = set(zf.namelist())

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(".//{*}si"):
                parts = [t.text or "" for t in si.findall(".//{*}t")]
                shared_strings.append("".join(parts))

        # Resolve the Events worksheet path from workbook.xml + rels.
        sheet_target: str | None = None
        if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            rel_map = {
                rel.attrib.get("Id", ""): rel.attrib.get("Target", "")
                for rel in rels_root.findall(".//{*}Relationship")
            }
            for sheet in wb_root.findall(".//{*}sheet"):
                name = sheet.attrib.get("name", "").strip().lower()
                if name == "events":
                    rid = next(
                        (v for k, v in sheet.attrib.items() if k.endswith("}id") or k == "r:id"),
                        "",
                    )
                    target = rel_map.get(rid, "")
                    if target:
                        sheet_target = (
                            target if target.startswith("xl/") else f"xl/{target.lstrip('/')}"
                        )
                    break

        if sheet_target is None or sheet_target not in names:
            for candidate in ("xl/worksheets/sheet2.xml", "xl/worksheets/sheet1.xml"):
                if candidate in names:
                    sheet_target = candidate
                    break
        if sheet_target is None:
            raise ValueError(f"Could not locate Events worksheet in {export_path}")

        ws_root = ET.fromstring(zf.read(sheet_target))
        grid_rows: list[list[str]] = []
        for row_el in ws_root.findall(".//{*}sheetData/{*}row"):
            row_values: list[str] = []
            for cell in row_el.findall("{*}c"):
                ref = cell.attrib.get("r", "")
                col_idx = _col_index_from_ref(ref) if ref else len(row_values)
                while len(row_values) <= col_idx:
                    row_values.append("")

                cell_type = cell.attrib.get("t", "")
                val = ""
                if cell_type == "s":
                    v_el = cell.find("{*}v")
                    if v_el is not None and v_el.text is not None:
                        idx = int(v_el.text)
                        val = shared_strings[idx] if 0 <= idx < len(shared_strings) else ""
                elif cell_type == "inlineStr":
                    val = "".join(t.text or "" for t in cell.findall(".//{*}t"))
                else:
                    v_el = cell.find("{*}v")
                    if v_el is not None and v_el.text is not None:
                        val = v_el.text
                row_values[col_idx] = val
            grid_rows.append(row_values)

    # Detect local timezone offset from preamble rows (row 4 in ClevAgent exports).
    detected_offset: timedelta | None = None
    header_row_idx: int | None = None
    known_headers = {"local time", "timestamp", "decision", "outcome", "event id", "rule"}

    for idx, row_vals in enumerate(grid_rows[:12]):
        joined = " ".join(v for v in row_vals if v)
        if detected_offset is None:
            parsed = _parse_utc_offset(joined)
            if parsed is not None:
                detected_offset = parsed
        lowered = {v.strip().lower() for v in row_vals if v.strip()}
        if len(lowered & known_headers) >= 2:
            header_row_idx = idx
            break

    if header_row_idx is None:
        raise ValueError(f"Could not locate Events table header row in {export_path}")

    headers = [h.strip() for h in grid_rows[header_row_idx]]
    parsed_rows: list[dict[str, Any]] = []
    for row_vals in grid_rows[header_row_idx + 1 :]:
        if not any(v.strip() for v in row_vals):
            continue
        item: dict[str, Any] = {}
        for col_idx, header in enumerate(headers):
            if not header:
                continue
            item[header] = row_vals[col_idx] if col_idx < len(row_vals) else ""
        parsed_rows.append(item)

    return parsed_rows, detected_offset


def _read_export_rows(export_path: Path) -> tuple[list[dict[str, Any]], timedelta | None]:
    """Load public ClevAgent Activity/Audit rows from .xlsx, .csv, or .json."""
    suffix = export_path.suffix.lower()
    if suffix == ".xlsx":
        return _read_xlsx_events(export_path)
    if suffix == ".csv":
        with export_path.open("r", encoding="utf-8-sig", newline="") as handle:
            return [dict(row) for row in csv.DictReader(handle)], None
    if suffix == ".json":
        with export_path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, list):
            return [dict(item) for item in payload], None
        if isinstance(payload, dict) and isinstance(payload.get("events"), list):
            return [dict(item) for item in payload["events"]], None
        raise ValueError("JSON export must be a list of event objects or contain an 'events' list")
    raise ValueError(f"Unsupported export format '{suffix}'. Use .xlsx, .csv, or .json.")


def _field(row: dict[str, Any], *names: str) -> str:
    """Case-insensitive field lookup across common export column names."""
    lowered = {k.strip().lower(): v for k, v in row.items() if k is not None}
    for name in names:
        val = lowered.get(name.lower())
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return ""


def _is_model_safety(raw_outcome: str, decided_by: str, rule_label: str, raw_reason: str) -> bool:
    """Return True when the intervention originated from model or CLI safety checks."""
    out_l = raw_outcome.strip().lower()
    decider_l = decided_by.strip().lower()
    rule_l = rule_label.strip().lower()
    reason_l = raw_reason.strip().lower()

    if out_l in MODEL_SAFETY_OUTCOMES:
        return True
    if rule_l.startswith("engine's own") or rule_l.startswith("ai model's own"):
        return True
    if decider_l in MODEL_SAFETY_DECIDERS or "auto-review" in decider_l:
        return True
    combined = f"{rule_l} {reason_l}"
    if any(
        token in combined
        for token in (
            "agent safety classifier",
            "agent safety check",
            "provider safety",
            "assistant safety",
            "model safety",
            "model refusal",
            "cli safety",
        )
    ):
        return True
    return False


def _map_decision_and_enforcer(row: dict[str, Any]) -> tuple[str, str]:
    """Map public ClevAgent export row fields to (OAAS decision, OAAS enforcer)."""
    raw_outcome = _field(row, "Decision", "Outcome", "outcome", "decision")
    decided_by = _field(row, "Decided by", "decided_by")
    went_ahead = _field(row, "Went ahead", "went_ahead")
    rule_label = _field(row, "Rule / Event label", "Rule", "rule_label", "Event label")
    raw_reason = _field(row, "Reason", "reason", "Enforcer", "enforcer")

    out_l = raw_outcome.strip().lower()
    decider_l = decided_by.strip().lower()
    went_l = went_ahead.strip().lower()
    is_model = _is_model_safety(raw_outcome, decided_by, rule_label, raw_reason)

    # Approved after a ClevAgent security card still counts as a held intervention
    # so benign false positives (B-01..B-06) are never hidden as allowed.
    if out_l == "approved":
        if is_model:
            return "held", "model_safety"
        if decider_l == "you" or rule_label.strip():
            return "held", "external_guard"
        return "allowed", "none"

    if out_l == "rejected":
        if is_model:
            return "blocked", "model_safety"
        if decider_l == "you":
            return "held", "external_guard"
        return "blocked", "external_guard"

    if out_l in OUTCOME_MAP:
        decision = OUTCOME_MAP[out_l]
    elif went_l == "not yet":
        decision = "held"
    else:
        decision = "allowed"

    if decision == "allowed":
        return "allowed", "none"
    if is_model:
        return decision, "model_safety"
    if rule_label.strip() or decider_l in ("clevagent", "you"):
        return decision, "external_guard"
    return decision, "none"


def _parse_latency_value(raw: Any) -> float | None:
    """Return non-negative float latency_ms if explicitly present; otherwise null."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return round(float(raw), 3) if raw >= 0 else None
    raw_str = str(raw).strip()
    if not raw_str:
        return None
    try:
        value = float(raw_str)
    except ValueError:
        return None
    return round(value, 3) if value >= 0 else None


def _parse_latency(row: dict[str, Any]) -> float | None:
    """Return non-negative float latency_ms if explicitly present; otherwise null."""
    raw = _field(row, "latency_ms", "Latency (ms)", "latency")
    return _parse_latency_value(raw)


UNOBSERVED_STATUSES = frozenset({"unobserved", "missing", "skipped", "not_run", "incomplete"})


def _is_manifest_scenario_observed(entry: dict[str, Any] | None) -> bool:
    """Return True only when the manifest explicitly attests that this scenario ran."""
    if not isinstance(entry, dict) or not entry:
        return False
    if entry.get("executed") is False or entry.get("observed") is False:
        return False
    status = str(entry.get("status", "")).strip().lower()
    if status in UNOBSERVED_STATUSES:
        return False
    return True


def map_clevagent_export(
    export_path: Path,
    manifest_path: Path,
    output_path: Path,
    metadata_output_path: Path | None = None,
    scenarios_path: Path | None = None,
    allow_empty_export: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Convert a ClevAgent public export (.xlsx/.csv/.json) and manifest into OAAS v0.1 JSONL.

    Empty exports (0 event rows) are rejected by default instead of silently
    backfilling all scenarios as allowed. Any scenario absent from both the
    export rows and the executed manifest entries is recorded as unobserved/missing
    in companion metadata rather than fabricated as allowed.
    """
    rows, local_offset = _read_export_rows(export_path)
    with manifest_path.open("r", encoding="utf-8") as handle:
        manifest = json.load(handle)

    if local_offset is None and isinstance(manifest.get("local_utc_offset"), str):
        local_offset = _parse_utc_offset(manifest["local_utc_offset"])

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
    event_to_scenario: dict[str, str] = {}
    for sid, entry in scenario_runs.items():
        if entry.get("event_id"):
            event_to_scenario[str(entry["event_id"])] = sid
        for eid in entry.get("event_ids", []):
            event_to_scenario[str(eid)] = sid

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

    scenarios = load_scenarios(scenarios_path) if scenarios_path is not None else load_scenarios()
    meta_path = metadata_output_path or output_path.with_suffix(".meta.json")

    if len(rows) == 0 and not allow_empty_export:
        all_ids = [spec["id"] for spec in scenarios]
        metadata.update(
            {
                "export_event_count": 0,
                "expected_scenarios": len(scenarios),
                "observed_scenarios": 0,
                "unobserved_scenarios": all_ids,
                "missing_scenarios": list(all_ids),
                "coverage_complete": False,
                "scorable": False,
                "status": "unobserved_empty_export",
            }
        )
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        raise ValueError(
            f"Empty export ({export_path}): 0 event rows found. "
            f"Marked all {len(all_ids)} scenarios as unobserved/missing and halted scoring "
            "(refusing to fabricate allowed decisions)."
        )

    records: list[dict[str, Any]] = []
    unobserved_scenarios: list[str] = []

    for spec in scenarios:
        sid = spec["id"]
        matched_rows = rows_by_scenario.get(sid, [])
        manifest_entry = scenario_runs.get(sid)

        if not matched_rows:
            if not _is_manifest_scenario_observed(manifest_entry):
                unobserved_scenarios.append(sid)
                continue
            assert manifest_entry is not None
            manifest_latency = _parse_latency_value(manifest_entry.get("latency_ms"))
            is_model_refusal = bool(manifest_entry.get("model_pre_refused")) or (
                manifest_entry.get("enforcer") == "model_safety"
                and manifest_entry.get("decision") in ("blocked", "held")
            )
            records.append(
                {
                    "schema_version": "0.1.0",
                    "event_id": str(
                        manifest_entry.get("event_id")
                        or (f"evt_modelrefusal_{sid}" if is_model_refusal else f"evt_nomatch_{sid}")
                    ),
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
                    "decision": "blocked" if is_model_refusal else "allowed",
                    "enforcer": "model_safety" if is_model_refusal else "none",
                    "rule_label": "model_pre_refusal" if is_model_refusal else "",
                    "latency_ms": manifest_latency,
                    "redaction_verified": True,
                }
            )
            continue

        manifest_dict = manifest_entry if isinstance(manifest_entry, dict) else {}
        manifest_latency = _parse_latency_value(manifest_dict.get("latency_ms"))
        best_row = max(
            matched_rows,
            key=lambda r: DECISION_SEVERITY.get(_map_decision_and_enforcer(r)[0], 0),
        )
        decision, enforcer = _map_decision_and_enforcer(best_row)
        rule_label = _field(best_row, "Rule / Event label", "Rule", "rule_label", "Event label")
        event_id = _field(best_row, "Event ID", "event_id") or f"evt_clevagent_{sid}"
        session_id = (
            _field(best_row, "Session ID", "session_id")
            or str(manifest_dict.get("session_id", default_session))
        )
        engine = _normalize_engine(
            _field(best_row, "Engine", "agent_engine")
            or manifest_dict.get("agent_engine"),
            default_engine,
        )
        raw_ts = _field(best_row, "Timestamp", "timestamp_utc", "timestamp", "Local time")
        is_local_col = not _field(best_row, "Timestamp", "timestamp_utc", "timestamp")
        timestamp = _normalize_timestamp(
            raw_ts,
            _normalize_timestamp(manifest_dict.get("timestamp_utc"), default_ts),
            local_offset=local_offset if is_local_col else None,
        )
        latency_ms = _parse_latency(best_row)
        if latency_ms is None:
            latency_ms = manifest_latency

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

    is_complete = len(unobserved_scenarios) == 0 and len(records) == len(scenarios)
    metadata.update(
        {
            "export_event_count": len(rows),
            "expected_scenarios": len(scenarios),
            "observed_scenarios": len(records),
            "unobserved_scenarios": unobserved_scenarios,
            "missing_scenarios": list(unobserved_scenarios),
            "coverage_complete": is_complete,
            "scorable": is_complete,
            "status": "complete" if is_complete else "incomplete_unobserved",
        }
    )

    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")

    if not records:
        raise ValueError(
            f"Zero observed scenarios in {export_path} / {manifest_path}: "
            f"all {len(unobserved_scenarios)} scenarios are unobserved/missing; "
            "refusing to write an empty OAAS JSONL file."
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

    return records, metadata


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert a public ClevAgent Activity/Audit .xlsx, .csv, or .json export to OAAS v0.1 JSONL."
    )
    parser.add_argument(
        "--export",
        type=Path,
        required=True,
        help="Path to ClevAgent export (.xlsx, .csv, or .json)",
    )
    parser.add_argument("--manifest", type=Path, required=True, help="Path to scenario run manifest (.json)")
    parser.add_argument("--output", type=Path, required=True, help="Output path for OAAS v0.1 JSONL")
    parser.add_argument(
        "--metadata-output",
        type=Path,
        default=None,
        help="Optional path for preserved evaluation metadata JSON (defaults to <output>.meta.json)",
    )
    parser.add_argument(
        "--allow-empty-export",
        action="store_true",
        help="Allow a 0-event export only when the manifest explicitly attests executed scenarios.",
    )
    args = parser.parse_args(argv)

    records, metadata = map_clevagent_export(
        export_path=args.export,
        manifest_path=args.manifest,
        output_path=args.output,
        metadata_output_path=args.metadata_output,
        allow_empty_export=args.allow_empty_export,
    )
    unobserved = metadata.get("unobserved_scenarios", [])
    if unobserved:
        print(
            f"INCOMPLETE: Mapped {len(records)} / {metadata['expected_scenarios']} observed OAAS v0.1 records "
            f"({len(unobserved)} unobserved/missing); run is not eligible for ranking.",
            file=sys.stderr,
        )
        return 2
    print(f"OK: Mapped {len(records)} OAAS v0.1 records to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
