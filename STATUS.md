# ColdRoute Implementation Status

Resumable status log for developers continuing work on this repository.

## Environment & Platform Observations
- OS: Windows (PowerShell 5.1)
- Python: 3.12.10 (`uv 0.11.14`, locked `uv.lock`)
- Node: v26.13.1 (`npm.cmd` 11.20.0; `npm.ps1` blocked by execution policy)
- Docker: Engine 29.6.2 (Linux), Compose v5.3.1
- OpenSSL: `C:\Program Files\Git\usr\bin\openssl.exe` verified via `python ops/bootstrap.py --profile staging --project coldroute-dev`
- Git branch: `main` (local only, no remote configured, no push authorized)

## Known Blockers / Explicit Deferrals
1. **Live SentinelAI integration (`M01`, `F07` live)**: No authorized SentinelAI HTTPS endpoint, CA, or per-service keys provided. Monitoring profile is implemented and unit/contract tested against a stub receiver; live export remains disabled by default and marked `Unverified`.
2. **Load & 24-hour soak trial (`L01`, `L02`, `S01`)**: Runners and runbooks provided; NOT started per instructions. Marked `Unverified`.
3. **PowerShell script policy**: Use `npm.cmd` instead of `npm` in PowerShell when execution policy blocks `npm.ps1`.
4. **Live `coldroute-verify` stopped cleanly**: All 10 containers stopped with volumes preserved (`docker compose -p coldroute-verify stop`). `coldroute-dev` is bootstrapped and ready to start.

## Milestone Tracker
- [x] Milestone 1: Foundation (repo, lockfiles, compose, bootstrap, migrations `0001`+`0002`, staging guard, repeatable seed, `/health`, `/ready`)
- [x] Milestone 2: Dispatch (named accounts, Argon2id sessions + CSRF, server-side RBAC + depot scope, trips, exclusive assignments, state transitions, planner UI)
- [x] Milestone 3: Recording (SQLite edge recorder, WAL+FULL, 20k cap, fixture mode + sensor adapter, real HTTPS upload, receipts, sequence uniqueness, outbox)
- [x] Milestone 4: Distribution (RabbitMQ exchange/queues/retries/parking, relay publisher confirms + mandatory routing, 2 rules consumers, inbox, ordered cursor, gap handling)
- [x] Milestone 5: Incidents (pure rules engine, trip-104 golden test, contact loss 60s, escalation 120s, ack/close/history, gap skip & late data, Mailpit notifications)
- [x] Milestone 6: Operator experience (responsive fleet board, trip chart + table alt, incident detail, device/user admin, safe CSV export, Playwright desktop 1280px & mobile 390px)
- [x] Milestone 7: Monitoring (opt-in profile, read-only per-service key files, allowlist, trace continuity, bounded queue, stub contract tests)
- [x] Milestone 8: Verification & handoff (`coldroute-verify` drills A01-A10, F01-F06, F08, F09, SMOKE all Passed; load runner & 24h runner provided; `acceptance.csv`, `docs/results.md`, runbooks updated)

## Resume Instructions
1. Read `docs/results.md` and `acceptance.csv` for verified cases and measurements.
2. Check `git log --oneline -n 15`.
3. To start the staging stack on `https://localhost:8447` / `http://127.0.0.1:8027`, run the commands in `README.md`.
