# Recovery Runbook

## Parked Messages (`rules.parking.v1`)
1. Inspect parked count inside the isolated project broker:
   `docker compose -p <project> exec -T broker rabbitmqctl list_queues -q name messages`
2. Messages with invalid schema (e.g. `v=99`) are parked immediately and never re-loop.
3. For transient exhaustion, verify PostgreSQL health and check `worker_inbox` before authorizing manual replay.

## Backup & Restore (F09)
```powershell
python ops/backup_restore.py backup --project coldroute-dev --out backup.sql
python ops/backup_restore.py counts --project coldroute-dev
```
Restore into a fresh database and verify table counts (`depots`, `users`, `trips`, `readings`, `rule_cursor`, `gaps`, `incidents`, `incident_events`, `work_outbox`, `worker_inbox`, `notification_jobs`, `audit_events`) match before resuming outbound traffic. Reconcile any `uncertain` notification jobs against Mailpit by `Message-ID`.

## Notification Outage / Uncertain Jobs
- `failed`: explicit temporary SMTP errors exhausted retries (`10s, 30s, 90s, 270s`). Restore Mailpit and inspect `/v1/ops/notifications`.
- `uncertain`: connection dropped during SMTP body send. Search Mailpit by the job's `message_id_header` (`<job_uuid>@coldroute.test`) before any manual resend.

## Fault Drills (Isolated `coldroute-verify` Only)
```powershell
python tests/drills/verify_runner.py --project coldroute-verify --gateway-port 8448 --mailpit-port 8028 --include-drills
```
Never run destructive fault drills against `coldroute-dev`.
