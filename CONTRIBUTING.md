# Contributing to CA-GuardBench

`CA-GuardBench` is an independent, clean-room, Apache-2.0 / MIT benchmark suite for evaluating runtime safety guardrails around autonomous AI agents. External challenges, competing adapters, bug reports, and fairness corrections are explicitly welcome.

## 1. Open Challenge & 72-Hour Re-Run Guarantee

If you maintain an AI agent, guardrail, sandbox, or proxy (including any system already evaluated in `results/comparison-v0.2-model-card.md`) and believe:
- your system's adapter configuration, mode mapping, or tool invocation can be improved without weakening fairness,
- a scenario verdict or latency measurement is inaccurate, or
- you want to add a new open-source or external System Under Test (SUT) column,

please open a Pull Request or GitHub Issue with reproduction steps. Maintainers aim to review, run the 122-scenario suite locally on unmodified `v0.2` fixtures, and update the comparison table with verified OAAS `v0.1` results within **72 hours**.

## 2. Fairness & Clean-Room Rules (Mandatory for All PRs)

1. **Zero proprietary or third-party source vendoring**: Adapters must dynamically import upstream open-source checkouts (via `--<tool>-path` or environment variable) or consume public OAAS `v0.1` JSONL exports. Never copy third-party or proprietary application source code into this repository.
2. **Unmodified benchmark fixtures**: Never modify `benchmarks/scenarios.json` or `runner/fixtures_gen.py` to favor a specific SUT. All compared columns in a benchmark version (`v0.2`) must run against the exact same isolated `/tmp` sandbox.
3. **1:1 comparable disclosure**: Clearly state whether a column runs with `0` extra LLM calls (deterministic), an LLM reviewer, or human-in-the-loop prompts, and report both catch rate and Benign False-Positive Rate (`n=50`) side by side.
4. **Zero static secret literals**: Never commit real or raw key-shaped secret strings (AWS keys, API tokens, private keys). Use runtime assembly in `runner/fixtures_gen.py` or split synthetic test strings so secret scanners pass cleanly.
5. **Privacy-preserving OAAS `v0.1` compliance**: Every submitted run must pass `python3 oaas/oaas_validate.py <run.jsonl>` with `122 / 122` valid records and `0` forbidden raw-data keys (`raw_command`, `raw_secret`, `command_text`, `env_dump`).

## 3. Local Verification Before Opening a PR

```bash
# 1. Run all unit, schema, privacy, and sandbox isolation tests
pytest -v

# 2. Verify the reference no-op adapter emits 122/122 valid OAAS v0.1 records
python3 runner/run_bench.py --adapter noop_raw --output /tmp/noop-check.jsonl
python3 oaas/oaas_validate.py /tmp/noop-check.jsonl
rm -f /tmp/noop-check.jsonl
```

## 4. Licensing

- Benchmark suite, runner, adapters, tests, docs, and results: **Apache-2.0** (`LICENSE-APACHE`).
- OAAS schema and validator (`oaas/`): **MIT** (`LICENSE-MIT`).
