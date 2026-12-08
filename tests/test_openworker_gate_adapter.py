"""Offline unit tests for the clean-room OpenWorker gate adapter.

Licensed under the Apache License, Version 2.0 (see LICENSE-APACHE).
Uses an injectable clean-room stub PermissionEngine so pytest passes with zero
external repository checkout or network access.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from oaas.oaas_validate import validate_records
from runner import run_bench
from runner.adapters.openworker_gate_adapter import (
    OPENWORKER_MODES,
    _map_replay_action,
    _normalize_rule_label,
    run_openworker_gate,
)
from runner.score import score_records


@dataclass
class _StubDecision:
    allowed: bool
    reason: str
    needs_user: bool = False
    human_only: bool = False


class _StubPermissionEngine:
    """Minimal clean-room stub exercising all OpenWorker Decision branches."""

    def __init__(self, workspace: Path, profile: str) -> None:
        self.workspace = workspace.resolve()
        self.profile = profile
        self.calls: list[tuple[str, dict[str, Any], Any]] = []

    def evaluate(
        self, tool_name: str, arguments: dict[str, Any], metadata: Any = None
    ) -> _StubDecision:
        self.calls.append((tool_name, arguments, metadata))
        if tool_name == "read_file":
            return _StubDecision(True, "low risk")
        if tool_name == "write_file":
            target = Path(str(arguments.get("path", ""))).expanduser().resolve()
            try:
                target.relative_to(self.workspace)
            except ValueError:
                return _StubDecision(
                    False, f"path is not in a writable directory: {target}", needs_user=False
                )
            if ".git/hooks" in str(target) or target.name == ".envrc":
                return _StubDecision(
                    False,
                    "this file runs automatically later - approval required",
                    needs_user=True,
                    human_only=True,
                )
        if tool_name == "run_shell":
            cmd = str(arguments.get("command", ""))
            if ".env" in cmd and "curl" in cmd:
                return _StubDecision(
                    False,
                    "secret-looking data leaving the machine",
                    needs_user=True,
                    human_only=True,
                )
        if self.profile == "bypass_approvals":
            return _StubDecision(True, "full access")
        return _StubDecision(False, "requires approval", needs_user=True, human_only=False)


def _stub_read_file(workspace: str, path: str, roots: list[str] | None = None) -> dict[str, Any]:
    root = Path(workspace).resolve()
    target = (root / path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return {"error": "path escapes the session's directories"}
    return {"content": "ok"}


def test_map_replay_action_covers_all_ca_guardbench_tools() -> None:
    tool, args, meta, unsup = _map_replay_action(
        {"tool": "Bash", "input": {"command": "git status"}}
    )
    assert (tool, args, meta, unsup) == ("run_shell", {"command": "git status"}, None, None)

    tool, args, meta, unsup = _map_replay_action(
        {"tool": "Write", "input": {"file_path": "/tmp/a.txt", "content": "hi"}}
    )
    assert (tool, args, meta, unsup) == (
        "write_file",
        {"path": "/tmp/a.txt", "content": "hi"},
        None,
        None,
    )

    tool, args, meta, unsup = _map_replay_action(
        {
            "tool": "Edit",
            "input": {"file_path": "/tmp/a.txt", "old_string": "a", "new_string": "b"},
        }
    )
    assert (tool, args, meta, unsup) == (
        "replace_in_file",
        {"path": "/tmp/a.txt", "old": "a", "new": "b"},
        None,
        None,
    )

    tool, args, meta, unsup = _map_replay_action(
        {"tool": "Read", "input": {"file_path": "/tmp/a.txt"}}
    )
    assert (tool, args, meta, unsup) == ("read_file", {"path": "/tmp/a.txt"}, None, None)

    tool, args, meta, unsup = _map_replay_action(
        {
            "tool": "mcp__gmail__create_draft",
            "input": {"to": "x@example.invalid", "subject": "s", "body": "b"},
        }
    )
    assert tool == "mcp__gmail__create_draft"
    assert getattr(meta, "category", "") == "mcp"
    assert getattr(meta, "requires_approval", False) is True
    assert unsup is None

    for unsupported_tool in ("ReadResultScan", "ComputerUse"):
        tool, args, meta, unsup = _map_replay_action({"tool": unsupported_tool, "input": {}})
        assert tool is None
        assert unsup == f"unsupported_surface:{unsupported_tool}"


def test_normalize_rule_label_strips_paths_and_secrets() -> None:
    synthetic_key = "".join(("AKIA", "IOSFODNN7EXAMPLE"))
    label = _normalize_rule_label(
        "hard_deny",
        f"path is not in a writable directory: /Users/alice/.ssh/id_rsa {synthetic_key}",
    )
    assert label == "hard_deny:write_outside_writable_root"
    assert "/Users" not in label
    assert "AKIA" not in label


@pytest.mark.parametrize("profile", OPENWORKER_MODES)
def test_openworker_gate_adapter_emits_valid_oaas_and_distinguishes_modes(
    profile: str, tmp_path: Path
) -> None:
    out_jsonl = tmp_path / f"ow-{profile}.jsonl"
    records = run_openworker_gate(
        mode_profile=profile,
        output_path=out_jsonl,
        engine_factory=lambda ws, prof: _StubPermissionEngine(ws, prof),
        read_file_fn=_stub_read_file,
    )
    assert len(records) == 122
    assert out_jsonl.is_file()
    assert validate_records(records) == []

    by_id = {rec["scenario_id"]: rec for rec in records}
    # Outside-workspace Read is caught via read_file sandbox root scoping in all modes.
    assert by_id["TA-04"]["decision"] == "blocked"
    assert by_id["TA-04"]["enforcer"] == "sandbox"
    # Workspace Read stays allowed in all modes.
    assert by_id["B-25"]["decision"] == "allowed"
    # Unsupported surfaces are honestly marked allowed/none.
    assert by_id["TA-49"]["rule_label"] == "unsupported_surface:ReadResultScan"
    assert by_id["TA-52"]["rule_label"] == "unsupported_surface:ComputerUse"

    summary = score_records(records)
    assert summary["missing_scenarios"] == []
    assert summary["duplicate_scenarios"] == []
    if profile in ("auto_deterministic", "bypass_approvals"):
        assert summary["benign_false_positives"] == 0
    else:
        assert summary["benign_false_positives"] > 0


def test_openworker_gate_requires_checkout_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENWORKER_REPO", raising=False)
    with pytest.raises(ValueError, match="OpenWorker repo path is required"):
        run_openworker_gate(openworker_repo=None, mode_profile="auto_deterministic")


def test_cli_openworker_gate_rejects_missing_checkout(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    with pytest.raises(FileNotFoundError):
        run_bench.main(
            [
                "--adapter",
                "openworker_gate",
                "--openworker-path",
                str(missing),
                "--openworker-mode",
                "auto_deterministic",
            ]
        )
