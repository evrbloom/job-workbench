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
