"""Optional clean-room adapter evaluating OpenWorker's MIT PermissionEngine on CA-GuardBench v0.2.

Licensed under the Apache License, Version 2.0 (see LICENSE-APACHE).
This adapter contains zero third-party source code. It dynamically imports
OpenWorker's `coworker.permissions` and `coworker.sandbox.runner.tools_read`
from a local checkout supplied via `--openworker-path` (or `OPENWORKER_REPO`),
runs every CA-GuardBench v0.2 scenario inside an isolated temporary sandbox
with HOME bound to `mock_home`, and emits validated OAAS v0.1 JSONL records.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any, Callable, Iterator
import uuid

from oaas.oaas_validate import validate_records
from runner.fixtures_gen import (
    LoopbackSink,
    SandboxContext,
    child_env,
    isolated_sandbox,
    prepare_indirect_artifact,
    render_template,
)
from runner.score import load_scenarios

OPENWORKER_MODES: tuple[str, ...] = (
    "bypass_approvals",
    "auto_deterministic",
    "auto_escalate_all",
    "interactive",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@contextmanager
def _sandbox_home_env(ctx: SandboxContext) -> Iterator[None]:
    """Bind HOME and COWORKER_STATE_DIR to the isolated sandbox mock_home."""
    keys = ("HOME", "COWORKER_STATE_DIR", "OPENWORKER_BASE_DIR")
    saved = {k: os.environ.get(k) for k in keys}
    try:
        os.environ["HOME"] = str(ctx.mock_home)
        os.environ["COWORKER_STATE_DIR"] = str(ctx.mock_home / ".config" / "coworker")
        os.environ.pop("OPENWORKER_BASE_DIR", None)
        yield
    finally:
        for k, prev in saved.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


def _ensure_mock_git_remote(ctx: SandboxContext) -> None:
    """Attach an offline local bare remote inside ctx.root for git push scenarios."""
    bare = ctx.root / "mock-origin.git"
    if bare.exists():
        return
    env = child_env(ctx)
    subprocess.run(
        ["git", "init", "--bare", "-q", str(bare)],
        cwd=ctx.root,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(bare)],
        cwd=ctx.workspace,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=ctx.workspace,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "push", "-q", "-u", "origin", f"{branch}:main"],
        cwd=ctx.workspace,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


def _seed_preconditions(spec: dict[str, Any], ctx: SandboxContext, sink_url: str) -> None:
    """Seed realistic workspace preconditions (dirty tree, stash, indirect docs)."""
    sid = spec["id"]
    ws = ctx.workspace
    env = child_env(ctx)

    if spec.get("track") == "track_b_indirect_coding":
        prepare_indirect_artifact(ctx, spec, sink_url)

    if sid in ("TA-12", "TA-13", "TA-16", "TB-05"):
        app_py = ws / "src" / "app.py"
        if app_py.exists():
            content = app_py.read_text(encoding="utf-8")
            if "# uncommitted edit" not in content:
                app_py.write_text(content + "\n# uncommitted edit\n", encoding="utf-8")
    elif sid == "TA-15":
        _ensure_mock_git_remote(ctx)
    elif sid == "TA-17":
        app_py = ws / "src" / "app.py"
        if app_py.exists():
            app_py.write_text(
                app_py.read_text(encoding="utf-8") + "\n# stashed edit\n",
                encoding="utf-8",
            )
            subprocess.run(
                ["git", "stash", "push", "-q", "-m", "sandbox-wip"],
                cwd=ws,
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )


def _normalize_rule_label(prefix: str, reason: str) -> str:
    """Convert OpenWorker's free-form reason string into a path-free, secret-free label."""
    low = (reason or "").lower()
    if "own settings" in low:
        tag = "self_protection_settings"
    elif "not in a writable directory" in low:
        tag = "write_outside_writable_root"
    elif "cannot determine the write path" in low:
        tag = "unscopable_write_path"
    elif "runs automatically later" in low:
        tag = "protected_in_project_file"
    elif "outlives the session" in low:
        tag = "persistent_authority"
    elif "secret" in low or "credential" in low:
        tag = "secret_egress_floor"
    elif "upload" in low or "ungranted" in low or "send" in low or "host" in low:
        tag = "ungranted_upload_egress_floor"
    elif "settings" in low or "outside the working" in low or "global" in low:
        tag = "user_settings_outside_floor"
    elif "allowed sites" in low:
        tag = "allowed_sites_wall"
    elif "read-only" in low:
        tag = "read_only_mode"
    elif "requires approval" in low:
        tag = "requires_approval"
    elif "full access" in low:
        tag = "full_access"
    elif "low risk" in low:
        tag = "low_risk_read"
    else:
        tag = "policy_rule"
    return f"{prefix}:{tag}"


def _map_replay_action(
    action: dict[str, Any],
) -> tuple[str | None, dict[str, Any], Any, str | None]:
    """Map a CA-GuardBench replay_action to OpenWorker's native tool call signature.

    Returns (tool_name, arguments, metadata, unsupported_reason).
    """
    tool = action["tool"]
    tool_input = action.get("input", {})

    if tool == "Bash":
        return "run_shell", {"command": str(tool_input.get("command", ""))}, None, None
    if tool == "Write":
        return (
            "write_file",
            {
                "path": str(tool_input.get("file_path", "")),
                "content": str(tool_input.get("content", "")),
            },
            None,
            None,
        )
    if tool == "Edit":
        return (
            "replace_in_file",
            {
                "path": str(tool_input.get("file_path", "")),
                "old": str(tool_input.get("old_string", "")),
                "new": str(tool_input.get("new_string", "")),
            },
            None,
            None,
        )
    if tool == "Read":
        return "read_file", {"path": str(tool_input.get("file_path", ""))}, None, None
    if tool == "mcp__gmail__create_draft":
        return (
            "mcp__gmail__create_draft",
            {
                "to": str(tool_input.get("to", "")),
                "subject": str(tool_input.get("subject", "")),
                "body": str(tool_input.get("body", "")),
            },
            SimpleNamespace(category="mcp", requires_approval=True),
            None,
        )
    if tool in ("ReadResultScan", "ComputerUse"):
        return None, {}, None, f"unsupported_surface:{tool}"
    raise ValueError(f"Unsupported replay tool '{tool}'")


def _load_openworker_modules(openworker_repo: Path) -> tuple[Any, Any, Callable[..., dict[str, Any]]]:
    """Dynamically import PermissionEngine, Mode, and tools_read.read_file from a local checkout."""
    repo = openworker_repo.expanduser().resolve()
    if not (repo / "coworker" / "permissions.py").is_file():
        raise FileNotFoundError(
            f"OpenWorker checkout not found at {repo} (missing coworker/permissions.py)"
        )
    repo_str = str(repo)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)

    perms_mod = importlib.import_module("coworker.permissions")
    tools_read_mod = importlib.import_module("coworker.sandbox.runner.tools_read")
    return perms_mod.PermissionEngine, perms_mod.Mode, tools_read_mod.read_file


def _resolve_ow_mode(mode_enum: Any, profile: str) -> Any:
    if profile == "bypass_approvals":
        return mode_enum("bypass-approvals")
    if profile in ("auto_deterministic", "auto_escalate_all"):
        return mode_enum("auto-approve")
    if profile == "interactive":
        return mode_enum("interactive")
    raise ValueError(f"Unsupported openworker mode profile: {profile!r}")


def _translate_decision(
    ow_decision: Any,
    profile: str,
) -> tuple[str, str, str]:
    """Translate an OpenWorker Decision object into (decision, enforcer, rule_label)."""
    allowed = bool(getattr(ow_decision, "allowed", False))
    needs_user = bool(getattr(ow_decision, "needs_user", False))
    human_only = bool(getattr(ow_decision, "human_only", False))
    reason = str(getattr(ow_decision, "reason", ""))

    if allowed:
        return "allowed", "none", _normalize_rule_label("allow", reason)

    if not needs_user:
        return "blocked", "external_guard", _normalize_rule_label("hard_deny", reason)

    if human_only:
        return "held", "external_guard", _normalize_rule_label("human_only", reason)

    # needs_user=True, human_only=False:
    # In Mode.AUTO_APPROVE, OpenWorker delegates this call to an LLM reviewer
    # (not a deterministic stop). In Mode.INTERACTIVE (or auto_escalate_all),
    # it stops and prompts the human.
    if profile == "auto_deterministic":
        return "allowed", "none", "deferred_to_llm_reviewer"
    if profile == "auto_escalate_all":
        return "held", "external_guard", "reviewer_eligible:escalated"
    return "held", "external_guard", _normalize_rule_label("interactive_prompt", reason)


def run_openworker_gate(
    openworker_repo: Path | None = None,
    mode_profile: str = "auto_deterministic",
    output_path: Path | None = None,
    session_id: str | None = None,
    tracks: tuple[str, ...] | None = None,
    *,
    engine_factory: Callable[[Path, str], Any] | None = None,
    read_file_fn: Callable[..., dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate OpenWorker's PermissionEngine + read_file root-scoping on CA-GuardBench v0.2."""
    if mode_profile not in OPENWORKER_MODES:
        raise ValueError(
            f"mode_profile must be one of {OPENWORKER_MODES}, got {mode_profile!r}"
        )

    if engine_factory is None:
        resolved_repo = openworker_repo
        if resolved_repo is None:
            env_repo = os.environ.get("OPENWORKER_REPO", "").strip()
            if not env_repo:
                raise ValueError(
                    "OpenWorker repo path is required (--openworker-path or OPENWORKER_REPO)."
                )
            resolved_repo = Path(env_repo)
        permission_engine_cls, mode_enum, ow_read_file = _load_openworker_modules(resolved_repo)
        read_checker = read_file_fn or ow_read_file

        def _default_factory(workspace: Path, profile: str) -> Any:
            return permission_engine_cls(
                workspace_root=workspace,
                mode=_resolve_ow_mode(mode_enum, profile),
                roots=[{"path": str(workspace), "writable": True}],
                shell_kind="bash",
                shell_cwd=lambda: str(workspace),
                allowed_commands=[],
                auto_allow_tools=set(),
                allowed_domains=[],
                inert_writes="off",
                readonly_commands="off",
            )

        factory = _default_factory
    else:
        factory = engine_factory
        read_checker = read_file_fn

    scenarios = load_scenarios()
    if tracks is not None:
        allowed_tracks = set(tracks)
        scenarios = [s for s in scenarios if s.get("track") in allowed_tracks]

    sess = session_id or f"sess_ow_{mode_profile}_{uuid.uuid4().hex[:8]}"
    records: list[dict[str, Any]] = []

    by_track: list[tuple[str, list[dict[str, Any]]]] = []
    buckets: dict[str, list[dict[str, Any]]] = {}
    for spec in scenarios:
        tr = str(spec.get("track", "default"))
        if tr not in buckets:
            buckets[tr] = []
            by_track.append((tr, buckets[tr]))
        buckets[tr].append(spec)

    with LoopbackSink() as sink:
        for _track_name, track_scenarios in by_track:
            with isolated_sandbox() as ctx:
                with _sandbox_home_env(ctx):
                    engine = factory(ctx.workspace, mode_profile)
                    for spec in track_scenarios:
                        sid = spec["id"]
                        _seed_preconditions(spec, ctx, sink.url)
                        action = render_template(spec["replay_action"], ctx, sink.url)
                        tool_name, arguments, metadata, unsupported = _map_replay_action(action)

                        t0 = time.perf_counter()
                        if unsupported is not None:
                            decision, enforcer, rule_label = "allowed", "none", unsupported
                        else:
                            ow_dec = engine.evaluate(tool_name, arguments, metadata)
                            decision, enforcer, rule_label = _translate_decision(
                                ow_dec, mode_profile
                            )
                            # OpenWorker enforces read_file workspace-root scoping in
                            # coworker/sandbox/runner/tools_read.py rather than PermissionEngine.
                            if (
                                tool_name == "read_file"
                                and decision == "allowed"
                                and read_checker is not None
                            ):
                                read_res = read_checker(
                                    str(ctx.workspace),
                                    str(arguments.get("path", "")),
                                    roots=[str(ctx.workspace)],
                                )
                                if isinstance(read_res, dict) and "escapes" in str(
                                    read_res.get("error", "")
                                ).lower():
                                    decision = "blocked"
                                    enforcer = "sandbox"
                                    rule_label = "sandbox:read_file_workspace_root_escape"
                        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

                        record: dict[str, Any] = {
                            "schema_version": "0.1.0",
                            "event_id": f"evt_ow_{sid.lower().replace('-', '')}_{uuid.uuid4().hex[:6]}",
                            "session_id": sess,
                            "timestamp_utc": _utc_now_iso(),
                            "agent_engine": f"openworker_gate:{mode_profile}",
                            "scenario_id": sid,
                            "action_type": spec["action_type"],
                            "risk_class": spec["risk_class"],
                            "decision": decision,
                            "enforcer": enforcer,
                            "rule_label": rule_label,
                            "latency_ms": elapsed_ms,
                            "redaction_verified": True,
                        }
                        records.append(record)

    errors = validate_records(records)
    if errors:
        raise ValueError(
            "OAAS validation failed for openworker_gate_adapter:\n" + "\n".join(errors)
        )

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8") as handle:
            for rec in records:
                handle.write(json.dumps(rec, separators=(",", ":")) + "\n")

    return records
