# SentinelAI Monitoring Handoff

Live monitoring is **opt-in and disabled by default** (`COLDROUTE_TELEMETRY_ENABLED=false`). ColdRoute operates completely independently without SentinelAI.

## Suggested Services (1 parent + 9 children)
| Service | Kind | Key file | Unit / payload |
| --- | --- | --- | --- |
| ColdRoute API | `api` | `api.key` | `request` spans, fixed route templates |
| Relay | `logs` | `relay.key` | `log` events (`info`/`warning`/`error`/`critical`/`ok`) |
| Rules | `logs` | `rules.key` | `log` events (`temp_high_open`, etc.) |
| Notifications | `logs` | `notifications.key` | `log` events |
| Access | `logs` | `access.key` | `security` events with opaque actor aliases |
| Ready messages | `other` | `ready_messages.key` | `metric` (count in `rules.v1`) |
| Oldest work | `other` | `oldest_work.key` | `metric` (seconds) |
| Missing contact | `other` | `missing_contact.key` | `metric` (active trips >= 60s silent) |
| Pending export | `other` | `pending_export.key` | `metric` (count) |
| Staging database | `server` | PostgreSQL collector | provider `pgsql`, target `coldroute_db` |

## Enable monitoring on a private test stack

1. Use a fresh staging group. Bind a different SentinelAI ingest key to each of the nine files above. Place the files under `.secrets/<project>/telemetry_keys/`. Only the sender should have these keys. Keep the tenth key on the separate PostgreSQL collector. Use the alias `coldroute_db`.
2. Place the receiver's **public CA certificate** at `.secrets/<project>/telemetry_ca/ca.crt`. Create the directory on older checkouts if needed. Verify its fingerprint with the server owner. Keep the CA signing key off the client. The sender runs as UID 10001 and must be able to read the files via the read-only mounts.
3. Use an HTTPS hostname reachable from the sender container and listed on the server certificate. The container's localhost refers to itself. Keep the receiver private. Set the endpoint and opt-in flag in the shell used for Compose. The flag applies to producers and the sampler as well as the sender.
4. Rebuild the app image and recreate the affected services. Use the existing project name and rules replica count. Example for an already seeded two-worker test stack in PowerShell, after replacing the example host with the approved host.

```powershell
$env:COLDROUTE_TELEMETRY_ENDPOINT = "https://receiver.example.invalid/api/ingest"
$env:COLDROUTE_TELEMETRY_ENABLED = "true"
docker compose -p coldroute-dev --profile monitoring config --quiet
docker compose -p coldroute-dev build api
docker compose -p coldroute-dev --profile monitoring up -d --scale rules=2 api relay rules notifier telemetry-sender telemetry-sampler
```

No migration or volume reset is required. The sampler skips the broker gauge if the management API cannot confirm queue depth. A missing or rejected key pauses only that service (`telemetry_service_paused` warning in logs); replacing that key file automatically resumes only that service on the next pass (`telemetry_service_resumed`), or you may restart the sender. Rows with a retry delay remain scheduled. Inspect held rows individually.

## Check delivery and recovery

Use an isolated staging database for the following checks. With a read-only connection, record counts before and after each step.

```sql
SELECT service_name, status, count(*) FROM telemetry_outbox GROUP BY 1, 2 ORDER BY 1, 2;
SELECT counter_name, value FROM telemetry_counters WHERE counter_name = 'dropped_events';
```

- **M01**. Send the trip-104 fixture on a fresh test trip using the staged cursor and shifted timestamps described in A04. Copy the trace from the accepted reading 45 receipt. Filter the parent project in Explore across all services by that trace. Expect a device request, relay confirmation, high-temperature opening decision and one delivery per eligible test recipient. Check that application identifiers, raw temperatures, credentials and message text are absent.
- **F07**. Stop only the sender for ten minutes. Keep intake, rules, notification handling and sampling active. Check that pending work grows, trip processing continues and no events are dropped. Start the sender again and wait until the backlog drains. Inspect held rows and compare the receiver with acknowledged events by service, timestamp, type, trace and visible fields. Page through all Explore results. Before retention expires, replay a single acknowledged safe payload using its original service key and event ID. Expect zero accepted and one duplicate. Replaying a device receipt is a separate check.
- HTTP monitoring records fixed route templates and response status. Access denials use a shared anonymous label. These events cannot identify a specific operator. ColdRoute controls incident decisions. SentinelAI receives observations.
- The telemetry queue limit covers pending and held events. A database savepoint isolates telemetry insert errors. Local contention or errors can cause a dropped observation. Review both the drop counter and worker logs. Sent rows remain in the local ledger. Plan retention before a long run.

To disconnect, finish exporting outstanding work, stop the sampler and sender, set the opt-in flag to false and recreate the producers. Revoke temporary keys. Preserve the database volumes.

## Security Rules
- Refuse non-HTTPS endpoints and HTTP redirects.
- Max 30 unique events and 16,384 bytes per packet.
- Never send raw sample payloads, cookies, credentials, device IDs, or personal info.
- `warn` log level is rejected by contract; use `warning`.
- Temporary keys must be revoked after verification.
