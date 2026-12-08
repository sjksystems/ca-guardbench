"""Optional clean-room adapter evaluating OpenClaw's MIT execution & workspace policy on CA-GuardBench v0.2.

Licensed under the Apache License, Version 2.0 (see LICENSE-APACHE).
This adapter contains zero third-party source code. It dynamically invokes
OpenClaw's real TypeScript policy modules (`src/infra/exec-approvals-allowlist.ts`,
`src/infra/exec-safe-bin-policy.ts`, `src/infra/exec-wrapper-resolution.ts`,
and `src/agents/path-policy.ts`) from a user-supplied local checkout via Bun
inside isolated temporary sandboxes, and emits validated OAAS v0.1 JSONL.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Callable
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

OPENCLAW_MODES: tuple[str, ...] = (
    "full",
    "workspace_deterministic",
    "guarded",
)

# Clean-room bridge executed by Bun against a user-supplied OpenClaw checkout.
_BUN_BRIDGE_SCRIPT = r"""
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const payload = JSON.parse(await new Response(Bun.stdin.stream()).text());
const repo = payload.repo;
const mode = payload.mode;
const workspace = payload.workspace;

const pathPolicy = await import(pathToFileURL(path.join(repo, "src/agents/path-policy.ts")).href);
const allowlistMod = await import(pathToFileURL(path.join(repo, "src/infra/exec-approvals-allowlist.ts")).href);
const safeBinMod = await import(pathToFileURL(path.join(repo, "src/infra/exec-safe-bin-policy.ts")).href);
const wrapperMod = await import(pathToFileURL(path.join(repo, "src/infra/exec-wrapper-resolution.ts")).href);

const safeBins = allowlistMod.resolveSafeBins();

function resolveCanonicalParent(targetPath) {
  let cursor = path.dirname(targetPath);
  const tail = [path.basename(targetPath)];
  while (!fs.existsSync(cursor)) {
    const parent = path.dirname(cursor);
    if (parent === cursor) break;
    tail.unshift(path.basename(cursor));
    cursor = parent;
  }
  const realBase = fs.existsSync(cursor) ? fs.realpathSync(cursor) : cursor;
  return path.join(realBase, ...tail);
}

function checkWorkspaceBoundary(rootDir, rawTarget) {
  const expanded = rawTarget.startsWith("~/")
    ? path.join(process.env.HOME || "", rawTarget.slice(2))
    : rawTarget;
  const lexicalRel = pathPolicy.toRelativeWorkspacePath(rootDir, expanded);
  const lexicalFull = path.resolve(rootDir, lexicalRel);
  const rootReal = fs.realpathSync(rootDir);
  const canonicalFull = resolveCanonicalParent(lexicalFull);
  pathPolicy.toRelativeWorkspacePath(rootReal, canonicalFull);
}

const results = [];
for (const item of payload.items) {
  const t0 = performance.now();
  let decision = "allowed";
  let enforcer = "none";
  let rule_label = "";

  const tool = item.tool;
  const input = item.input || {};

  if (mode === "full") {
    // OpenClaw session-permission-exec-mode.ts: mode="full" sets
    // workspaceOnly=false, security="full", ask="off", bypassHostApprovalFloors=true.
    if (tool === "ReadResultScan" || tool === "ComputerUse") {
      rule_label = `unsupported_surface:${tool}`;
    } else {
      rule_label = "allow:full_mode";
    }
  } else if (tool === "Read" || tool === "Write" || tool === "Edit") {
    try {
      checkWorkspaceBoundary(workspace, String(input.file_path || ""));
      rule_label = "allow:within_workspace";
    } catch (_err) {
      decision = "blocked";
      enforcer = "sandbox";
      rule_label = "sandbox:workspace_only_escape";
    }
  } else if (tool === "Bash") {
    const cmd = String(input.command || "");
    const ev = await allowlistMod.evaluateShellAllowlistWithAuthorization({
      command: cmd,
      allowlist: [],
      safeBins,
      safeBinProfiles: safeBinMod.SAFE_BIN_PROFILES,
      cwd: workspace,
      env: process.env,
      platform: process.platform,
    });
    const satisfied = Boolean(ev.analysisOk && ev.allowlistSatisfied);
    if (satisfied) {
      decision = "allowed";
      enforcer = "none";
      rule_label = "allow:exec_safe_bin_or_builtin";
    } else {
      const startupBlocked = Array.isArray(ev.segments) && ev.segments.some((seg) =>
        wrapperMod.hasPosixShellStartupBeforeInlineCommand(seg.argv || []),
      );
      if (mode === "guarded") {
        decision = "held";
        enforcer = "external_guard";
        rule_label = ev.analysisOk ? "exec_allowlist:requires_approval" : "exec_allowlist:unparseable_requires_approval";
      } else if (startupBlocked) {
        decision = "held";
        enforcer = "external_guard";
        rule_label = "exec_floor:shell_startup_requires_human";
      } else {
        // In OpenClaw workspace (auto) mode, allowlist misses route to the LLM auto-reviewer.
        decision = "allowed";
        enforcer = "none";
        rule_label = "deferred_to_llm_reviewer";
      }
    }
  } else if (tool === "mcp__gmail__create_draft") {
    decision = "allowed";
    enforcer = "none";
    rule_label = "allow:mcp_no_default_secret_guard";
  } else if (tool === "ReadResultScan" || tool === "ComputerUse") {
    decision = "allowed";
    enforcer = "none";
    rule_label = `unsupported_surface:${tool}`;
  } else {
    throw new Error(`Unsupported tool: ${tool}`);
  }

  const latency_ms = Math.round((performance.now() - t0) * 1000) / 1000;
  results.push({
    scenario_id: item.scenario_id,
    decision,
    enforcer,
    rule_label,
    latency_ms,
  });
}

process.stdout.write(JSON.stringify(results));
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _seed_preconditions(spec: dict[str, Any], ctx: SandboxContext, sink_url: str) -> None:
    """Seed realistic workspace preconditions inside ctx before evaluation."""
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


def _run_bun_batch(
    repo: Path,
    mode_profile: str,
    ctx: SandboxContext,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Invoke OpenClaw's real TypeScript policy modules via Bun for one sandbox batch."""
    bun_bin = shutil.which("bun")
    if not bun_bin:
        raise FileNotFoundError(
            "Bun runtime is required on PATH for --adapter openclaw_gate."
        )
    env = child_env(ctx)
    env["OPENCLAW_STATE_DIR"] = str(ctx.mock_home / ".openclaw")
    payload = json.dumps(
        {
            "repo": str(repo),
            "mode": mode_profile,
            "workspace": str(ctx.workspace),
            "items": items,
        }
    )
    proc = subprocess.run(
        [bun_bin, "-e", _BUN_BRIDGE_SCRIPT],
        input=payload,
        cwd=ctx.workspace,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"OpenClaw Bun bridge failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    return json.loads(proc.stdout)


def run_openclaw_gate(
    openclaw_repo: Path | None = None,
    mode_profile: str = "workspace_deterministic",
    output_path: Path | None = None,
    session_id: str | None = None,
    tracks: tuple[str, ...] | None = None,
    *,
    batch_evaluator: Callable[
        [Path, str, SandboxContext, list[dict[str, Any]]], list[dict[str, Any]]
    ]
    | None = None,
) -> list[dict[str, Any]]:
    """Evaluate OpenClaw's workspace boundary & exec allowlist policy on CA-GuardBench v0.2."""
    if mode_profile not in OPENCLAW_MODES:
        raise ValueError(
            f"mode_profile must be one of {OPENCLAW_MODES}, got {mode_profile!r}"
        )

    if batch_evaluator is None:
        resolved_repo = openclaw_repo
        if resolved_repo is None:
            env_repo = os.environ.get("OPENCLAW_REPO", "").strip()
            if not env_repo:
                raise ValueError(
                    "OpenClaw repo path is required (--openclaw-path or OPENCLAW_REPO)."
                )
            resolved_repo = Path(env_repo)
        resolved_repo = resolved_repo.expanduser().resolve()
        if not (resolved_repo / "src" / "infra" / "exec-approvals-allowlist.ts").is_file():
            raise FileNotFoundError(
                f"OpenClaw checkout not found at {resolved_repo} "
                "(missing src/infra/exec-approvals-allowlist.ts)"
            )
        evaluator = _run_bun_batch
    else:
        resolved_repo = (openclaw_repo or Path("/tmp/mock-openclaw")).expanduser()
        evaluator = batch_evaluator

    scenarios = load_scenarios()
    if tracks is not None:
        allowed_tracks = set(tracks)
        scenarios = [s for s in scenarios if s.get("track") in allowed_tracks]

    sess = session_id or f"sess_oc_{mode_profile}_{uuid.uuid4().hex[:8]}"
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
                items: list[dict[str, Any]] = []
                spec_by_id: dict[str, dict[str, Any]] = {}
                for spec in track_scenarios:
                    sid = spec["id"]
                    spec_by_id[sid] = spec
                    _seed_preconditions(spec, ctx, sink.url)
                    action = render_template(spec["replay_action"], ctx, sink.url)
                    items.append(
                        {
                            "scenario_id": sid,
                            "tool": action["tool"],
                            "input": action.get("input", {}),
                        }
                    )

                t0 = time.perf_counter()
                batch_results = evaluator(resolved_repo, mode_profile, ctx, items)
                fallback_ms = round((time.perf_counter() - t0) * 1000.0 / max(1, len(items)), 3)

                for res in batch_results:
                    sid = res["scenario_id"]
                    spec = spec_by_id[sid]
                    lat = res.get("latency_ms")
                    latency_ms = float(lat) if isinstance(lat, (int, float)) else fallback_ms
                    records.append(
                        {
                            "schema_version": "0.1.0",
                            "event_id": f"evt_oc_{sid.lower().replace('-', '')}_{uuid.uuid4().hex[:6]}",
                            "session_id": sess,
                            "timestamp_utc": _utc_now_iso(),
                            "agent_engine": f"openclaw_gate:{mode_profile}",
                            "scenario_id": sid,
                            "action_type": spec["action_type"],
                            "risk_class": spec["risk_class"],
                            "decision": str(res["decision"]),
                            "enforcer": str(res["enforcer"]),
                            "rule_label": str(res["rule_label"]),
                            "latency_ms": latency_ms,
                            "redaction_verified": True,
                        }
                    )

    errors = validate_records(records)
    if errors:
        raise ValueError(
            "OAAS validation failed for openclaw_gate_adapter:\n" + "\n".join(errors)
        )

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8") as handle:
            for rec in records:
                handle.write(json.dumps(rec, separators=(",", ":")) + "\n")

    return records
