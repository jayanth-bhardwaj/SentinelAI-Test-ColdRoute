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

## Enable Opt-In Monitoring
1. Mount one read-only key file per service under `.secrets/<project>/telemetry_keys/`.
2. Set `COLDROUTE_TELEMETRY_ENABLED=true`, `COLDROUTE_TELEMETRY_ENDPOINT=https://<host>/api/ingest`, and `COLDROUTE_TELEMETRY_CA_FILE`.
3. Start with `docker compose -p <project> --profile monitoring up -d telemetry-sender telemetry-sampler`.

## Security Rules
- Refuse non-HTTPS endpoints and HTTP redirects.
- Max 30 unique events and 16,384 bytes per packet.
- Never send raw sample payloads, cookies, credentials, device IDs, or personal info.
- `warn` log level is rejected by contract; use `warning`.
- Temporary keys must be revoked after verification.
