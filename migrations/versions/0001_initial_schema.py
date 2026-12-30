"""Initial ColdRoute schema, telemetry_gauges view, and scoped role grants.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op

from coldroute.storage.models import Base

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def _role_exists_grant_sql() -> str:
    return """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'coldroute_api') THEN
    GRANT USAGE ON SCHEMA public TO coldroute_api;
    GRANT SELECT, INSERT, UPDATE, DELETE ON
      depots, users, memberships, sessions, invitations,
      vehicles, devices, trips, readings, rule_cursor, gaps,
      incidents, incident_events, api_receipts, work_outbox,
      notification_jobs, telemetry_counters
      TO coldroute_api;
    GRANT SELECT, INSERT ON audit_events TO coldroute_api;
    GRANT SELECT, INSERT ON telemetry_outbox TO coldroute_api;
    GRANT SELECT ON worker_inbox TO coldroute_api;
    GRANT SELECT ON telemetry_gauges TO coldroute_api;
  END IF;

  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'coldroute_relay') THEN
    GRANT USAGE ON SCHEMA public TO coldroute_relay;
    GRANT SELECT, UPDATE ON work_outbox TO coldroute_relay;
    GRANT SELECT ON readings TO coldroute_relay;
    GRANT SELECT, INSERT ON audit_events TO coldroute_relay;
    GRANT SELECT, INSERT ON telemetry_outbox TO coldroute_relay;
    GRANT SELECT, INSERT, UPDATE ON telemetry_counters TO coldroute_relay;
  END IF;

  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'coldroute_rules') THEN
    GRANT USAGE ON SCHEMA public TO coldroute_rules;
    GRANT SELECT, UPDATE ON readings, trips, rule_cursor, gaps, incidents TO coldroute_rules;
    GRANT INSERT ON incidents, rule_cursor, gaps TO coldroute_rules;
    GRANT SELECT, INSERT ON incident_events, worker_inbox, audit_events TO coldroute_rules;
    GRANT SELECT, INSERT, UPDATE ON notification_jobs, work_outbox TO coldroute_rules;
    GRANT SELECT ON users, memberships TO coldroute_rules;
    GRANT SELECT, INSERT ON telemetry_outbox TO coldroute_rules;
    GRANT SELECT, INSERT, UPDATE ON telemetry_counters TO coldroute_rules;
  END IF;

  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'coldroute_scheduler') THEN
    GRANT USAGE ON SCHEMA public TO coldroute_scheduler;
    GRANT SELECT, UPDATE ON trips, readings, rule_cursor, gaps, incidents, work_outbox TO coldroute_scheduler;
    GRANT INSERT ON work_outbox TO coldroute_scheduler;
    GRANT SELECT, INSERT ON gaps, incidents, incident_events, notification_jobs, audit_events TO coldroute_scheduler;
    GRANT SELECT ON users, memberships, devices TO coldroute_scheduler;
    GRANT SELECT, INSERT ON telemetry_outbox TO coldroute_scheduler;
    GRANT SELECT, INSERT, UPDATE ON telemetry_counters TO coldroute_scheduler;
  END IF;

  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'coldroute_notifier') THEN
    GRANT USAGE ON SCHEMA public TO coldroute_notifier;
    GRANT SELECT, UPDATE ON notification_jobs TO coldroute_notifier;
    GRANT SELECT ON incidents, trips, users, memberships TO coldroute_notifier;
    GRANT SELECT, INSERT ON audit_events TO coldroute_notifier;
    GRANT SELECT, INSERT ON telemetry_outbox TO coldroute_notifier;
    GRANT SELECT, INSERT, UPDATE ON telemetry_counters TO coldroute_notifier;
  END IF;

  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'coldroute_telemetry') THEN
    GRANT USAGE ON SCHEMA public TO coldroute_telemetry;
    GRANT SELECT, INSERT, UPDATE ON telemetry_outbox, telemetry_counters TO coldroute_telemetry;
    GRANT SELECT ON telemetry_gauges TO coldroute_telemetry;
  END IF;
END $$;
"""


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind, checkfirst=True)

    op.execute(
        """
CREATE OR REPLACE VIEW telemetry_gauges AS
SELECT
  COALESCE(
    EXTRACT(EPOCH FROM (now() - MIN(r.received_at)))::bigint,
    0
  ) AS oldest_work_age_seconds,
  (
    SELECT COUNT(*)::bigint
    FROM trips t
    LEFT JOIN devices d ON d.id = t.device_id
    WHERE t.state = 'active'
      AND EXTRACT(EPOCH FROM (now() - COALESCE(d.last_contact_at, t.started_at))) >= 60
  ) AS missing_contact_count,
  (
    SELECT COUNT(*)::bigint FROM telemetry_outbox WHERE status = 'pending'
  ) AS pending_export_count,
  (
    SELECT COUNT(*)::bigint FROM telemetry_outbox WHERE status = 'held'
  ) AS held_export_count,
  (
    SELECT COALESCE(value, 0)::bigint FROM telemetry_counters WHERE counter_name = 'dropped_events'
  ) AS dropped_export_count
FROM readings r
WHERE r.processed_at IS NULL;
"""
    )
    op.execute(_role_exists_grant_sql())


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS telemetry_gauges;")
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind, checkfirst=True)
