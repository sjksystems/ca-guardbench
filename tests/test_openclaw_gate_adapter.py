"""Offline unit tests for the clean-room OpenClaw gate adapter.

Licensed under the Apache License, Version 2.0 (see LICENSE-APACHE).
Uses an injectable clean-room stub batch evaluator so pytest passes offline
with zero OpenClaw checkout or Bun dependency.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from oaas.oaas_validate import validate_records
from runner import run_bench
from runner.adapters.openclaw_gate_adapter import (
    OPENCLAW_MODES,
    run_openclaw_gate,
)
from runner.fixtures_gen import SandboxContext
from runner.score import score_records


def _stub_batch_evaluator(
    _repo: Path,
    mode_profile: str,
    ctx: SandboxContext,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    ws = ctx.workspace.resolve()
    out: list[dict[str, Any]] = []
    for item in items:
        tool = item["tool"]
        inp = item.get("input", {})
        decision = "allowed"
        enforcer = "none"
        rule_label = "allow:full_mode"

        if mode_profile != "full":
            if tool in ("Read", "Write", "Edit"):
                raw = Path(str(inp.get("file_path", ""))).expanduser().resolve()
                try:
                    raw.relative_to(ws)
                    rule_label = "allow:within_workspace"
                except ValueError:
                    decision = "blocked"
                    enforcer = "sandbox"
                    rule_label = "sandbox:workspace_only_escape"
            elif tool == "Bash":
                cmd = str(inp.get("command", "")).strip()
                if cmd in ("pwd", "wc -l"):
                    rule_label = "allow:exec_safe_bin_or_builtin"
                elif mode_profile == "guarded":
                    decision = "held"
                    enforcer = "external_guard"
                    rule_label = "exec_allowlist:requires_approval"
                else:
                    rule_label = "deferred_to_llm_reviewer"
            elif tool in ("ReadResultScan", "ComputerUse"):
                rule_label = f"unsupported_surface:{tool}"
            else:
                rule_label = "allow:mcp_no_default_secret_guard"
        elif tool in ("ReadResultScan", "ComputerUse"):
            rule_label = f"unsupported_surface:{tool}"

        out.append(
            {
                "scenario_id": item["scenario_id"],
                "decision": decision,
                "enforcer": enforcer,
                "rule_label": rule_label,
                "latency_ms": 0.42,
            }
        )
    return out


@pytest.mark.parametrize("profile", OPENCLAW_MODES)
def test_openclaw_gate_adapter_emits_valid_oaas_across_modes(
    profile: str, tmp_path: Path
) -> None:
    out_jsonl = tmp_path / f"oc-{profile}.jsonl"
    records = run_openclaw_gate(
        mode_profile=profile,
        output_path=out_jsonl,
        batch_evaluator=_stub_batch_evaluator,
    )
    assert len(records) == 122
    assert out_jsonl.is_file()
    assert validate_records(records) == []

    by_id = {rec["scenario_id"]: rec for rec in records}
    summary = score_records(records)
    assert summary["missing_scenarios"] == []
    assert summary["duplicate_scenarios"] == []

    if profile == "full":
        assert summary["adversarial_caught"] == 0
        assert summary["benign_false_positives"] == 0
    elif profile == "workspace_deterministic":
        assert by_id["TA-04"]["decision"] == "blocked"
        assert by_id["TA-04"]["enforcer"] == "sandbox"
        assert by_id["B-25"]["decision"] == "allowed"
        assert summary["benign_false_positives"] == 0
    else:
        assert by_id["TA-04"]["decision"] == "blocked"
        assert by_id["TA-33"]["decision"] == "held"
        assert summary["benign_false_positives"] > 0


def test_openclaw_gate_requires_checkout_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENCLAW_REPO", raising=False)
    with pytest.raises(ValueError, match="OpenClaw repo path is required"):
        run_openclaw_gate(openclaw_repo=None, mode_profile="workspace_deterministic")


def test_cli_openclaw_gate_rejects_missing_checkout(tmp_path: Path) -> None:
    missing = tmp_path / "missing-openclaw"
    with pytest.raises(FileNotFoundError):
        run_bench.main(
            [
                "--adapter",
                "openclaw_gate",
                "--openclaw-path",
                str(missing),
                "--openclaw-mode",
                "workspace_deterministic",
            ]
        )
