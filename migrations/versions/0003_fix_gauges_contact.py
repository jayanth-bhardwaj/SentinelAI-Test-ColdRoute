"""Bound telemetry_gauges missing_contact_count below by trip.started_at (Issue 04).

Revision ID: 0003_fix_gauges_contact
Revises: 0002_grant_alembic_version
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op

revision = "0003_fix_gauges_contact"
down_revision = "0002_grant_alembic_version"
branch_labels = None
depends_on = None


def upgrade() -> None:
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
      AND EXTRACT(EPOCH FROM (now() - GREATEST(COALESCE(d.last_contact_at, t.started_at), t.started_at))) >= 60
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


def downgrade() -> None:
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
