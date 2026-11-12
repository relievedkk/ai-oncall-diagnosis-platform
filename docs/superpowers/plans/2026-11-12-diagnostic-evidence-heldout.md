# Diagnostic evidence and grouped holdout implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Audit real evidence gaps and prepare a reproducible, label-isolated 36-case RCAEval evaluation without model spending.

**Architecture:** Keep existing fixed all54 entry points unchanged. Add small inventory, dataset preparation, frozen prediction and separate scoring modules, reusing existing evidence/packet/attempt contracts.

**Tech Stack:** Python, Pandas/PyArrow, Pydantic, pytest; existing Hugging Face client for data files.

**Spec:** `docs/superpowers/specs/2026-11-12-diagnostic-evidence-heldout-design.md` (approved 2026-11-12; user requests direct native execution without further routine approvals).

## Global Constraints

- Exclude all prior `(suite, system, root_cause_service, fault)` groups, repetitions, incident/window overlaps and whole-case duplicates.
- Fixed source revision `afeacb11bcc94dadfd1c8f483ee4377b2b8b614e`; 36 cases, 3 systems × 6 faults × 2 groups; deterministic seed `20261112`.
- Develop only on old data; freeze implementation before opening new telemetry; do not score new baseline before model predictions are frozen or offline-only retirement is explicit.
- Default zero model calls; no real infrastructure writes or online API migration; retain 16 KiB packet budget and old evidence permissions.
- Predictions do not contain labels; scoring runs separately after full-batch finalization. Failures/not_run remain in the fixed denominator.
- Do not invent evidence or claim independent third-party audit. Missing sources and corrupt files differ.

## Review Focus

- Labels in directory names, provenance, exception strings and Parquet metadata must not enter diagnosis.
- Reordered inputs, repeated groups and anonymous ID reuse must not change selection or bypass identity.
- Changed source/files/packets/predictions and missing/duplicate answers must invalidate scoring.
- No-Trace and no-log data remain valid tasks; unsupported metric units remain unknown.
- Offline-only scoring retires the set; later model runs cannot reuse it as an independent holdout.

### Task 1: Evidence inventory

**Files:** Create `app/evaluation/evidence_inventory.py`, `tests/test_evidence_inventory.py`.

**Interfaces:** `inventory_case(view, evidence) -> dict` (no answers/model access); `audit_inventory(pilot) -> dict` with current evidence extraction, family/source counts, explicit gaps and available provenance.

- [ ] Write behavior tests for raw columns not extracted, missing mechanism fields, unknown units, no Trace, and log/source accounting without label/raw-message output.
- [ ] Run failing tests; implement inventory and JSON/Markdown reporting; run focused tests.
- [ ] Re-run old54 extraction, preserving source/input fingerprints and current-vs-historical distinction.

### Task 2: Group selection and anonymous publication

**Files:** Create `app/evaluation/heldout_dataset.py`, `tests/test_heldout_dataset.py`.

**Interfaces:** `select_cases(index, exposed, seed=20261112) -> list[dict]`; `publish_dataset(selection, source_root, exposed_roots, destination) -> dict`.

- [ ] Write tests for all repetitions excluded, system/incident windows, deterministic selection, insufficient grid, duplicate telemetry, path escape and label-free task metadata.
- [ ] Run failing tests; implement canonical group selection, fixed revision provenance and staged atomic publication of tasks + sealed mapping with file digests.
- [ ] Keep real download/selection pending until diagnosis/prediction modules are frozen; test with local Parquet fixtures.

### Task 3: Frozen zero-label evaluation

**Files:** Create `app/evaluation/heldout_protocol.py`, `app/evaluation/heldout_cli.py`, `tests/test_heldout_protocol.py`.

**Interfaces:** `prepare_run(tasks, output) -> manifest`; `finalize_run(output, mode) -> manifest`; validation creates frozen packets, unscored local baselines and inventory. Separate score command consumes finalization, not task-preparation labels.

- [ ] Test real preparation with synthetic raw Parquet, unavailable optional sources, corrupt files, source/data/packet tampering, existing output reuse and offline retirement.
- [ ] Run failing tests; implement source/dependency/config snapshots, strict file allowlist and baseline freeze; no model factory in validate path.
- [ ] Live mode remains explicitly gated by user choice. Reuse existing single-pass journal only with dataset-bound identities and no retry; if not exercised, document that real model acceptance is pending.

### Task 4: Independent full-denominator scoring

**Files:** Create `app/evaluation/heldout_score.py`, `tests/test_heldout_score.py`.

**Interfaces:** `score_run(run_dir, answers_file, *, offline_only=False) -> dict` verifies finalization/digests before reading answers; reports baseline separately from optional model results.

- [ ] Test hand-calculated accuracy, Wilson interval, failures/refusals/not_run, baseline-vs-confirmed distinction, wrong/missing/duplicate answers and modified predictions.
- [ ] Run failing tests; implement batch freeze verification and fixed-denominator per-system/type/source statistics, report generation and CLI score routing.
- [ ] Ensure scoring consumes the fixed selection hash and marks offline-only retirement; repeated scoring is idempotent and cannot enable later live reuse.

### Task 5: Real data preparation and verification

**Files:** Add `docs/grouped-holdout-evaluation.md`; update README and execution record; save runtime-only raw files/reports under `.runtime/rcaeval/grouped-heldout-20261112/`.

- [ ] Freeze app/source/lock and collect historical exposure manifest; deterministically select36 and download only approved telemetry at fixed revision.
- [ ] Verify source metadata against pinned index, timestamps, exact content duplicates and exposure groups; publish anonymized tasks and sealed answers separately.
- [ ] Run old54 inventory and new36 zero-label preflight; retain unscored baseline and evidence gaps, no new test answers consumed by diagnosis.
- [ ] Run focused regressions, Ruff/Bandit and appropriate full suite; obtain fresh independent code review and fix material findings with regression tests.
- [ ] Document actual commands, outputs, limitations and pending model acceptance. Keep the implemented feature isolated for user review; do not merge/push without authorization.

## Execution decisions

- Native execution selected by user; routine plan/worktree/test steps do not require another confirmation.
- Scope contains one cohesive evaluation subsystem; extraction changes require proven omissions and may correctly be zero if no missing source is found.
- Existing `.venv` can be used with the isolated checkout on PYTHONPATH; existing `.runtime` data is read-only input, not copied wholesale.
