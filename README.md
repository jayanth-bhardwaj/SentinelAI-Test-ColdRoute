# ColdRoute

Distributed cold-chain monitoring and logistics platform (Project 3 of 3 for testing SentinelAI).

This is an independently usable private staging application implementing the specification in [ColdRoute-Blueprint.md](ColdRoute-Blueprint.md). No SentinelAI endpoint, live vehicle, cloud service, or production data is required.

## Quick Start (Windows PowerShell)

```powershell
python ops/bootstrap.py --profile staging --project coldroute-dev
docker compose -p coldroute-dev build
docker compose -p coldroute-dev up -d --wait db broker mailpit
docker compose -p coldroute-dev run --rm setup migrate
docker compose -p coldroute-dev run --rm setup seed
docker compose -p coldroute-dev up -d --wait api gateway relay scheduler notifier
docker compose -p coldroute-dev up -d --wait --scale rules=2 rules
docker compose -p coldroute-dev --profile demo up -d edge
docker compose -p coldroute-dev ps
```

Note on PowerShell execution policy: when running frontend npm scripts directly on Windows hosts where `npm.ps1` is blocked, use `npm.cmd`.

## Local Endpoints (loopback only)
- **Dispatch console & HTTPS API**: `https://localhost:8447`
- **Mailpit test inbox viewer**: `http://127.0.0.1:8027`
- PostgreSQL, RabbitMQ AMQP, and RabbitMQ management ports remain internal to Docker.

Trust instructions for the generated development CA and local seeded account credentials are written to `.secrets/coldroute-dev/CA_TRUST.txt` and `.secrets/coldroute-dev/seed_passwords.json` (git-ignored).

## Safe Stop (preserves persistent volumes)

```powershell
docker compose -p coldroute-dev stop
```

## Documentation
- [STATUS.md](STATUS.md) — resumable implementation status and known blockers
- [docs/architecture.md](docs/architecture.md) — components, trust boundaries, data model
- [docs/results.md](docs/results.md) — verified results, commands, resource peaks
- [acceptance.csv](acceptance.csv) — acceptance matrix with actual test status
- [ops/runbooks/operations.md](ops/runbooks/operations.md) — operations & troubleshooting
- [ops/runbooks/recovery.md](ops/runbooks/recovery.md) — failure recovery drills
- [ops/runbooks/soak-24h.md](ops/runbooks/soak-24h.md) — 24-hour soak trial procedure (not started)
- [ops/runbooks/sentinelai-handoff.md](ops/runbooks/sentinelai-handoff.md) — opt-in monitoring setup
