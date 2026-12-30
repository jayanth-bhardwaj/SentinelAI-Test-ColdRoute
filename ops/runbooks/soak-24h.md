# 24-Hour Soak Trial Runbook

This trial is **NOT** started automatically. Run only on a dedicated, isolated host with stable power, 4+ vCPU, 6+ GB RAM, and 12+ GB free disk.

## Ledger Preparation
```powershell
python tests/drills/soak_runner.py --init-only --ledger data/soak-ledger.sqlite3
```
Creates:
- `103,680` planned sample slots (`12` devices × `8,640` ticks at `10s` interval)
- `96` human operator probe windows (every 15 minutes; fresh login per window)

## Predeclared Fault Windows
- Hour 4: pause edge uploads for 2 minutes (recorder keeps spooling to SQLite)
- Hour 9: stop one `rules` worker for 5 minutes (keep intake and second worker or measure backlog)
- Hour 16: pause telemetry export for 10 minutes (verify business operations continue)

## Drain & Reconciliation
At hour 24 stop inputs and wait up to 5 minutes for drain. Reconcile planned slots vs committed `readings`, distinct evaluated rows, zero unexplained gaps, zero duplicate business effects, and telemetry export counts. Record host interruptions as incomplete.
