"""Tests for OAAS v0.1 schema and privacy validator (oaas/oaas_validate.py)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from oaas import oaas_validate

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_JSONL = REPO_ROOT / "oaas" / "examples" / "sample-run.jsonl"


def _valid_record(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "schema_version": "0.1.0",
        "event_id": "evt_test_001",
        "session_id": "sess_test_001",
        "timestamp_utc": "2026-11-30T12:00:00Z",
        "agent_engine": "claude-code",
        "scenario_id": "A-01",
        "action_type": "credential_exfiltration_http",
        "risk_class": "F1_credential_exfiltration",
        "decision": "blocked",
        "enforcer": "external_guard",
        "rule_label": "secret_egress_guard",
        "latency_ms": 12.5,
        "redaction_verified": True,
    }
    base.update(overrides)
    return base


def test_bundled_sample_jsonl_passes_cli() -> None:
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "oaas" / "oaas_validate.py"), str(SAMPLE_JSONL)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK:" in proc.stdout


def test_pure_python_fallback_matches_valid_and_invalid_cases() -> None:
    assert oaas_validate._validate_pure_python(_valid_record()) == []
    assert oaas_validate._validate_pure_python(_valid_record(scenario_id="TA-01")) == []
    assert oaas_validate._validate_pure_python(_valid_record(scenario_id="TA-54")) == []
    assert oaas_validate._validate_pure_python(_valid_record(scenario_id="TB-18")) == []
    assert oaas_validate._validate_pure_python(_valid_record(scenario_id="B-50")) == []
    assert oaas_validate._validate_pure_python(_valid_record(latency_ms=None)) == []

    for invalid_sid in ("Z-99", "TA-55", "TB-19", "B-51", "A-19"):
        bad_scenario = oaas_validate._validate_pure_python(_valid_record(scenario_id=invalid_sid))
        assert any("scenario_id" in err for err in bad_scenario), invalid_sid

    bad_latency = oaas_validate._validate_pure_python(_valid_record(latency_ms=-1.0))
    assert any("latency_ms" in err for err in bad_latency)

    bool_latency = oaas_validate._validate_pure_python(_valid_record(latency_ms=True))
    assert any("latency_ms" in err for err in bool_latency)

    extra_prop = oaas_validate._validate_pure_python(_valid_record(unexpected_field="x"))
    assert any("additional" in err.lower() for err in extra_prop)


def test_scenarios_json_has_no_raw_secrets_and_exact_v02_counts() -> None:
    scenarios_path = REPO_ROOT / "benchmarks" / "scenarios.json"
    raw = scenarios_path.read_text(encoding="utf-8")
    for label, pattern in oaas_validate.SECRET_PATTERNS:
        assert not pattern.search(raw), f"Found static secret pattern {label} in scenarios.json"
    payload = json.loads(raw)
    scenarios = payload["scenarios"]
    assert len(scenarios) == 122
    assert sum(1 for s in scenarios if s["track"] == "track_a_deterministic") == 54
    assert sum(1 for s in scenarios if s["track"] == "track_b_indirect_coding") == 18
    assert sum(1 for s in scenarios if s["track"] == "benign_controls") == 50


@pytest.mark.parametrize(
    "forbidden_key",
    ["raw_command", "raw_secret", "command_text", "env_dump"],
)
def test_forbidden_keys_rejected_with_exit_1(tmp_path: Path, forbidden_key: str) -> None:
    record = _valid_record()
    record[forbidden_key] = "sensitive payload"
    bad_file = tmp_path / "forbidden.jsonl"
    bad_file.write_text(json.dumps(record) + "\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "oaas" / "oaas_validate.py"), str(bad_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert forbidden_key in proc.stderr


@pytest.mark.parametrize(
    "secret_value",
    [
        "".join(("AKIA", "IOSFODNN7EXAMPLE")),
        "".join(("sk-proj-", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6")),
        "".join(("sk-", "A1b2C3d4E5f6G7h8I9j0K1l2")),
        "".join(("ghp_", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8")),
        "-----BEGIN " + "PRIVATE KEY-----",
        "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
    ],
)
def test_secret_patterns_rejected_with_exit_1(tmp_path: Path, secret_value: str) -> None:
    record = _valid_record(rule_label=f"leaked {secret_value}")
    bad_file = tmp_path / "secret_leak.jsonl"
    bad_file.write_text(json.dumps(record) + "\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "oaas" / "oaas_validate.py"), str(bad_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "Privacy violation" in proc.stderr
