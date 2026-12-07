# Changelog

All notable capabilities of the public offline showcase are documented in this file.

## [Unreleased]

### Added
- **Three-tier data model & schema migrations**: Separated `Job`, `JobSnapshot`, `SearchObservation`, and `RawResponse` tables with 27 incremental SQLite schema migrations (`schema_migrations.py`).
- **Hierarchical deduplication & conflict protection**: Deduplicates incoming jobs across `source_job_id`, canonical URL, and SHA-256 fingerprint, while rejecting conflicting explicit identities on the same canonical URL with HTTP `409 job_identity_conflict` and full-batch rollback.
- **Explainable TOML rule engine**: Evaluates hard exclusions, title signals, and JD paragraph signals from declarative TOML configuration, recording field-level `MatchReason` evidence and clearing stale scores on rule failure (`match_score.failed`).
- **Per-item SAVEPOINT isolation & safe CSV export**: Isolates per-item capture parse/persistence errors via `session.begin_nested()`, preserves valid items with `partial` / `rank_gaps` diagnostics, and exports 18-column UTF-8 BOM CSV with formula-prefix escaping.
- **Flow execution & epoch fencing**: Enforces idempotent start claims (`409 idempotency_mismatch`), monotonic `execution_epoch` and `task_attempt` validation (`stale execution binding`, `stale task attempt`), capture-driven list completion to `waiting` JD state, and strict legacy vs. frozen-plan query scope isolation.
- **Offline isolation & cross-platform CI**: Enforces process-local `sys.addaudithook` boundaries (`offline_safety.py`), fail-closed `ConfigBundle` guardrail validation, cross-platform `requirements-dev.txt`, and GitHub Actions Offline CI (`.github/workflows/ci.yml`).

### Changed & Fixed
- **Zero-seed schema migrations**: Removed hardcoded historical operational seed inserts and production-record special cases from migrations `004` and `017`, backed by explicit regression assertions verifying zero business rows on fresh SQLite initialization.
- **Late-observation freshness protection**: Guarded `job_service.upsert_jobs` and non-DOM `capture_ingest._upsert_job` against out-of-order stale observations (`capturedAt` / `observed_at < last_seen_at`), preserving newer entity facts while expanding `first_seen_at` backward and counting late replays as `unchanged`.
- **Strict comma-grouped salary parsing**: Updated `salary.parse_salary` to require valid 3-digit thousands grouping (`15,000-20,000元/月`) and full-expression matching, returning `None` bounds instead of fabricated values on malformed, unitless, inverted, or ambiguous labels.
- **Unified capture & reparse failure classification**: Shared `_classify_apply_outcome` between `ingest_captures` and `reparse_raw_responses` so per-item `SAVEPOINT` write failures are never discarded (marking mixed results `partial` and all-failed batches `failed` with failing positions retained in both `raw.parse_error` and `capture_anomalies`).
- **Dynamic default cities**: Removed hardcoded legacy default city from `GET /api/flows/current` (`api/search_execution.py`), deriving `selectionOptions.defaultCities` dynamically from `ConfigBundle.site_scope(source)`.
- **CLI summary & documentation hardening**: Made `scripts/offline_demo.py` print a concise JSON summary by default (keeping full `summary.json` on disk and adding `--verbose`), split `README.md` into dual parallel transaction branches, moved large JSON receipts to `docs/verification.md`, and documented the `100,000`-row synchronous CSV export cap in `docs/contracts.md`.
