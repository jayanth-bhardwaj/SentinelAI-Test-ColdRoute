# ColdRoute Verification Results (Sanitized)

## Environment & Versions
- OS: Windows (PowerShell 5.1)
- Python: `3.12.10` (`uv 0.11.14`, locked `uv.lock`)
- Node.js: `26.13.1` (`npm.cmd 11.20.0`, locked `apps/web/package-lock.json`)
- Docker Engine: `29.6.2` (Linux containers), Docker Compose `v5.3.1`
- Runtime images: `postgres:17-alpine`, `rabbitmq:4.0-management-alpine`, `axllent/mailpit:v1.21`, `caddy:2.9-alpine`, `coldroute-app:local`, `coldroute-gateway:local`
- Isolation: all live acceptance checks and fault drills ran against project `coldroute-verify` (`https://localhost:8448`, Mailpit `http://127.0.0.1:8028`). `coldroute-dev` was bootstrapped (`python ops/bootstrap.py --profile staging --project coldroute-dev`) and never mutated by drills. No SentinelAI, store, or Relay Desk containers exist on this host.

## Bugs Found & Fixed During Live Verification
1. **Least-privilege `/ready` grant (`0002_grant_alembic_version`)**: `coldroute_api` could not `SELECT alembic_version` on a fresh DB, causing `/ready` to return `503`. Added migration `0002_grant_alembic_version.py` and re-verified from an empty PostgreSQL volume.
2. **Concurrent `READ COMMITTED` identity-map staleness (`A08`)**: Under concurrent `/incidents/{id}/ack`, SQLAlchemy returned a cached `Incident` instance after `SELECT ... FOR UPDATE`, causing the losing request to hit `uq_incident_events_version` (`500`) instead of `412`. Added `.execution_options(populate_existing=True)` to all 9 `with_for_update()` lock queries in `src/coldroute/storage/services.py`. Re-ran `A08`: `[200, 412]` with idempotent replay `200` and 1 acknowledgement event.
3. **Playwright strict-mode selector**: Updated `apps/web/tests/e2e/console.spec.ts` to scope assertions to `.desktop-table` (1280px) and `.trip-cards` (390px) and test opening Trip Detail + toggling the table alternative.

## Commands Executed
```powershell
.venv\Scripts\pytest.exe tests/unit -v
.venv\Scripts\ruff.exe check src edge tests ops
.venv\Scripts\mypy.exe src edge
npm.cmd --prefix "apps/web" run typecheck
npm.cmd --prefix "apps/web" test
npm.cmd --prefix "apps/web" run build
python ops/bootstrap.py --profile staging --project coldroute-dev
.venv\Scripts\python.exe ops/bootstrap.py --profile verify --project coldroute-verify --gateway-port 8448 --mailpit-port 8028
docker compose -p coldroute-verify up -d --wait db broker mailpit
docker compose -p coldroute-verify run --rm setup migrate   # x2 (idempotent)
docker compose -p coldroute-verify run --rm setup seed      # x2 (identical counts)
docker compose -p coldroute-verify up -d --wait api gateway relay scheduler notifier
docker compose -p coldroute-verify up -d --wait --scale rules=2 rules
.venv\Scripts\python.exe tests/drills/verify_runner.py --project coldroute-verify --gateway-port 8448 --mailpit-port 8028 --include-drills --out data/verify-results.json
.venv\Scripts\python.exe tests/drills/verify_extra_drills.py --project coldroute-verify --gateway-port 8448 --out data/verify-extra.json
npm.cmd --prefix "apps/web" run test:e2e
.venv\Scripts\python.exe tests/drills/soak_runner.py --init-only --ledger data/soak-ledger-dryrun.sqlite3
docker compose -p coldroute-verify stop
```

## Summary of Results
- **Python unit & contract tests**: `17 passed` (`7.97s`)
- **Static checks**: `ruff` 0 errors; `mypy` 0 errors (39 files)
- **Frontend**: `tsc --noEmit` OK; `vitest` `2 passed`; `vite build` OK (`180.88 kB` JS gzip `55.36 kB`)
- **Playwright E2E (`desktop-1280` & `mobile-390`)**: `4 passed` (`3.3s`) over live `https://localhost:8448`
- **Live acceptance & fault drills (`coldroute-verify`)**: `19 passed, 0 failed` (`A01–A10`, `F01–F06`, `F08`, `F09`, `SMOKE`)
- **Idempotent seed counts (run 1 & run 2)**: `depots=3, users=6, memberships=5, vehicles=12, devices=12, trips=4, readings=6`

## Resource Usage Snapshot (`docker stats --no-stream` on `coldroute-verify`)
| Container | CPU % | Memory | Limit % |
| --- | --- | --- | --- |
| `broker` | 1.37% | 94.62 MiB | 2.51% |
| `api` | 0.64% | 78.46 MiB | 2.08% |
| `db` | 0.52% | 66.89 MiB | 1.77% |
| `notifier` | 0.53% | 61.64 MiB | 1.63% |
| `rules-2` | 15.05% | 59.74 MiB | 1.58% |
| `relay` | 1.25% | 59.52 MiB | 1.58% |
| `scheduler` | 0.00% | 56.59 MiB | 1.50% |
| `rules-1` | 0.07% | 53.25 MiB | 1.41% |
| `mailpit` | 3.43% | 31.67 MiB | 0.84% |
| `gateway` | 0.00% | 20.67 MiB | 0.55% |
| **Total (10 containers)** | — | **~583 MiB** | — |

Recommended host baseline remains 4 vCPU, 6 GB RAM, 12 GB free disk for staging headroom.

## Unverified / Deferred Items
- **`M01` & `F07` (live SentinelAI export)**: No authorized SentinelAI HTTPS endpoint, CA certificate, or per-service key files were supplied. Live export remains disabled (`COLDROUTE_TELEMETRY_ENABLED=false`). Contract validation passed against `fixtures/telemetry/*` and stubbed receiver responses (`accepted`, `duplicate`, `401`, `422`, `429`, `302`, timeout).
- **`L01` (Baseline 2,160) & `L02` (Burst 6,000)**: Opt-in runner implemented at `tests/drills/load_runner.py` (`--enable-load`); not executed in this session.
- **`S01` (24-hour soak trial)**: Runner and ledger implemented (`tests/drills/soak_runner.py`), dry-run initialized `103,680` slots and `96` probe windows; NOT started per instructions.
- **Remote CI / GitHub Actions**: Workflow committed at `.github/workflows/ci.yml`; no remote configured and no push authorized.

## Quick Start & Safe Stop
See [README.md](../README.md) and [ops/runbooks/operations.md](../ops/runbooks/operations.md). Use `docker compose -p coldroute-dev stop` to preserve persistent volumes. Raw logs, `.secrets/`, and `data/` remain strictly git-ignored.
