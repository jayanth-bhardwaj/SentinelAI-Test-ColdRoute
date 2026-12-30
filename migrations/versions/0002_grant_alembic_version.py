"""Grant SELECT on alembic_version to coldroute_api for /ready probe.

Revision ID: 0002_grant_alembic_version
Revises: 0001_initial_schema
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op

revision = "0002_grant_alembic_version"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'coldroute_api') THEN
    GRANT SELECT ON alembic_version TO coldroute_api;
  END IF;
END $$;
"""
    )


def downgrade() -> None:
    op.execute(
        """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'coldroute_api') THEN
    REVOKE SELECT ON alembic_version FROM coldroute_api;
  END IF;
END $$;
"""
    )
