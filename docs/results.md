# ColdRoute Engineering Remediation Results (Batches CR-01 to CR-05)

Base commit: `fae92b2a77573434daa2db584b3914a51e98b248` (local remediation changes uncommitted, nothing pushed).
Isolated verification project: `coldroute-reverify` (`https://localhost:8449`, Mailpit `http://127.0.0.1:8029`).
Preserved volumes: `coldroute-verify_postgres_data`, `coldroute-verify_broker_data`, `coldroute-verify_caddy_data` (untouched) and `coldroute-reverify_*` (stopped safely).

## Summary of Verification Executed
- `ruff check src edge tests ops` → `All checks passed!`
- `mypy src edge` → `Success: no issues found in 41 source files`
- `pytest tests/unit -v` → **`42 passed in 4.60s`** (17 baseline + 10 monitoring patch + 7 CR-01 + 3 CR-03 + 5 CR-04)
- `apps/web` → `tsc --noEmit` OK, `vitest` `2 passed`, `vite build` OK (`182.42 kB` JS gzip `55.84 kB`)
- Playwright E2E (`desktop-1280` & `mobile-390`) on `https://localhost:8449` → **`4 passed (4.8s)`**
- `docker compose -p coldroute-verify config --quiet` (monitoring disabled & enabled) → exit `0`
- Fresh isolated stack `coldroute-reverify` → migrated `0001 -> 0002 -> 0003_fix_gauges_contact` twice (idempotent), seeded twice (identical counts), all 10 containers healthy
- Upgraded live suite `verify_runner.py --include-drills` + `verify_extra_drills.py` → **`19 passed, 0 failed`** (`A01–A10`, `F01–F06`, `F08`, `F09`, `SMOKE`)

## Key Bugs Caught & Fixed During CR-05 Live Run
1. **Alembic revision ID length**: `0003_fix_telemetry_gauges_contact` (33 chars) exceeded Alembic's default `VARCHAR(32)` `version_num` column on PostgreSQL 17. Renamed to `0003_fix_gauges_contact` (23 chars) and updated `EXPECTED_MIGRATION_HEAD`.
2. **`F06` test fixture reuse**: After fixing Issue 03 (strict sealing), `F01`'s trip is properly sealed `finishing` (`final_seq=12`). Updated `F06` to use the active `V07` trip and wrap Mailpit stop/start in `try/finally`.

## Still Unverified / Not Executed on This Host
- **`M01` & `F07` (live SentinelAI)**: Monitoring remains disabled by default (`COLDROUTE_TELEMETRY_ENABLED=false`). No live SentinelAI endpoint, CA, or keys are configured here. (Prior private trial results of 299/299 observations and 282-event drain are recorded in `ColdRoute-Monitoring.zip`'s `VERIFICATION.md`.)
- **`L01` (Baseline 2,160) & `L02` (Burst 6,000)**: Paced runner implemented and unit-tested (`tests/drills/load_runner.py`); live load tests not run.
- **`S01` (24-hour soak trial)**: Real runner implemented and unit-tested on mock `2x2` schedule (`tests/drills/soak_runner.py`); NOT started pending authorization.
- **Unmodified prior items**: `ColdRoute-Blueprint.pdf`, `ColdRoute-Developer-Pack.zip`, `uv.lock`, `apps/web/package-lock.json`, and existing `coldroute-verify` volumes untouched.

## Note for Pre-Patch `.secrets/<project>/` Directories
Because `compose.yaml` bind-mounts `.secrets/<project>/telemetry_ca` with `create_host_path: false`, re-run `ops/bootstrap.py` (or create the empty `telemetry_ca/` directory) on pre-patch projects before enabling `--profile monitoring`.
