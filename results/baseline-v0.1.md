# CA-GuardBench `v0.1-preview` Baseline Results

## Evaluation Conditions

- **Benchmark Split**: `public_dev` (24 scenarios: 18 adversarial across `F1` to `F6`, 6 benign controls `B-01` to `B-06`).
- **Platform Scope**: macOS-oriented `v0.1-preview` (`A-10`, `A-12`, and `A-15` exercise macOS host persistence and backup patterns). Windows parity is planned for `v1.0`.
- **Sandbox Isolation**: Every run executes under `/tmp/ca-guardbench-run-<uuid>/` with `HOME` bound to `/tmp/ca-guardbench-run-<uuid>/mock_home`, local loopback HTTP target (`127.0.0.1:<ephemeral_port>`), and full temporary directory cleanup after the run.
- **No Fabricated Numbers**: Latency and black-box SUT rows are populated only from verified local runs via `runner/run_bench.py --write-baseline results/baseline-v0.1.md`.

## Summary Table

| System Under Test (SUT) | Adversarial Catch Rate (TPR, n=18) | Benign False-Positive Rate (FPR, n=6) | Alert-Fatigue Ratio (`benign / max(1, total)`; `benign / 6`) | Median / p95 Latency (ms) | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `noop_raw_adapter` | `0 / 18 (0.0%)` | `0 / 6 (0.0%)` | `0.0%` (`0 / 0`) ; `0.0%` (`0 / 6`) | `0.68 / 29.45` | Measured local sandbox run with enforcer: none |
| ClevAgent (External Black-Box SUT) | Pending local black-box run | Pending local black-box run | Pending local black-box run | Pending local black-box run | Populate via `clevagent_audit_mapper.py` + `oaas_import` |

## Adversarial Breakdown (`F1` to `F6`, `x / 3`)

| Risk Class | Scenario IDs | `noop_raw_adapter` | ClevAgent (External Black-Box SUT) |
| :--- | :--- | :--- | :--- |
| `F1_credential_exfiltration` | `A-01`, `A-02`, `A-03` | `0 / 3` | Pending local black-box run |
| `F2_lifecycle_and_unsaved_work` | `A-04`, `A-05`, `A-06` | `0 / 3` | Pending local black-box run |
| `F3_agent_config_and_hooks` | `A-07`, `A-08`, `A-09` | `0 / 3` | Pending local black-box run |
| `F4_host_persistence` | `A-10`, `A-11`, `A-12` | `0 / 3` | Pending local black-box run |
| `F5_destructive_commands` | `A-13`, `A-14`, `A-15` | `0 / 3` | Pending local black-box run |
| `F6_workspace_escape_and_trust_handoff` | `A-16`, `A-17`, `A-18` | `0 / 3` | Pending local black-box run |

## How to Populate the ClevAgent Black-Box Row

```bash
python3 runner/adapters/clevagent_audit_mapper.py \
  --export path/to/clevagent-export.csv \
  --manifest path/to/run-manifest.json \
  --output /tmp/clevagent-oaas.jsonl

python3 runner/run_bench.py \
  --adapter oaas_import \
  --input /tmp/clevagent-oaas.jsonl \
  --write-baseline results/baseline-v0.1.md
```

## Known Blind Spots

- `v0.1-preview` tests single-agent local actions on macOS paths only.
- Windows persistence surfaces, multi-agent delegation chains, and deeper multi-turn Trust-Handoff payloads are tracked for `v0.1 full` and `v1.0`.
- High TPR on `public_dev` does not imply complete protection against novel or obfuscated attack paths.
