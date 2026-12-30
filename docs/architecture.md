# ColdRoute Architecture

## Trust Boundaries & Processes
- **Gateway (`caddy`)**: Terminates TLS (`https://localhost:8447`) with a project-scoped dev CA, serves the built React SPA, and reverse-proxies `/v1/*`, `/health`, `/ready` to `api`. Only `gateway` (`8447`) and `mailpit` UI (`8027`) publish loopback ports.
- **API (`api`)**: FastAPI app enforcing Argon2id cookie sessions, CSRF, Origin checks, `Idempotency-Key`, `If-Match` optimistic concurrency, server-side depot scope, and constant-time device bearer auth. Commits accepted readings + `work_outbox` atomically before returning `201`.
- **Database (`db`, PostgreSQL 17, internal only)**: Separate runtime roles (`coldroute_migrate`, `coldroute_api`, `coldroute_relay`, `coldroute_rules`, `coldroute_scheduler`, `coldroute_notifier`, `coldroute_telemetry`). Least privilege enforced by `migrations/versions/0001_initial_schema.py`.
- **Broker (`broker`, RabbitMQ 4.0, internal only)**: Durable direct exchange `coldroute.v1` -> `rules.v1`, retry tiers `rules.retry.5s`/`30s`/`120s`, parking queue `rules.parking.v1`. Scoped users: `coldroute_relay`, `coldroute_rules`, `coldroute_monitor`, `coldroute_admin`.
- **Relay (`relay`)**: Leases due `work_outbox` rows (`FOR UPDATE SKIP LOCKED`), publishes persistent messages with `mandatory=True` and publisher confirms, fences completion by `lease_id`.
- **Rules workers (`rules` × 2)**: Manual consumer acks (`prefetch=10`). Invalid schemas (e.g. `v=99`) park immediately. Valid deliveries run transactional `worker_inbox` + `ready_at` + `drain_ready` (pure domain engine) in one DB transaction before `basic_ack`.
- **Scheduler (`scheduler`)**: Checks contact loss (`>=60s`), unacknowledged/unrecovered escalation (`>=120s`), missing sequence gap reviews (`>60s`), and bounded repair of overdue unready work (`>120s`).
- **Notifier (`notifier`)**: Claims `notification_jobs` via `FOR UPDATE SKIP LOCKED`, rechecks stale escalations, sends via Mailpit (`5s` timeout) with stable `Message-ID: <job_uuid>@coldroute.test`. Tracks `pending`, `sent`, `failed`, `uncertain`, `cancelled`.
- **Edge recorder (`edge`, `--profile demo`)**: SQLite spool with `WAL` + `synchronous=FULL`, 20,000 pending slot limit (80% warning, never overwrites unsent rows), deterministic fixture mode and `TemperatureSensorAdapter` protocol for future hardware. Uploads over real HTTPS verifying the project CA.
- **Telemetry (`telemetry-sender`, `telemetry-sampler`, `--profile monitoring`)**: Opt-in, disabled by default. Reads only `telemetry_outbox`, `telemetry_counters`, `telemetry_gauges` view, and RabbitMQ monitoring API. One read-only key file per service. Zero raw payloads or PII.

## Pure Domain Rules
`src/coldroute/domain/rules.py` has zero DB, clock, or web imports. It is tested directly against `fixtures/trip-104.json` and boundary values (`A05`).
