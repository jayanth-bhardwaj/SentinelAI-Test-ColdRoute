"""Retention cleanup helpers (Issue 27).

Never removes unsent/pending/held work, audit history, or permanent device
deduplication records in `readings`.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import delete
from sqlalchemy.orm import Session

from coldroute.storage.db import db_now
from coldroute.storage.models import ApiReceipt, TelemetryOutbox


def purge_expired_api_receipts(session: Session) -> int:
    now = db_now(session)
    res = session.execute(delete(ApiReceipt).where(ApiReceipt.expires_at <= now))
    return int(getattr(res, "rowcount", 0) or 0)


def purge_sent_telemetry(session: Session, retention_days: int = 7) -> int:
    now = db_now(session)
    cutoff = now - dt.timedelta(days=max(1, retention_days))
    res = session.execute(
        delete(TelemetryOutbox).where(
            TelemetryOutbox.status == "sent",
            TelemetryOutbox.acknowledged_at.is_not(None),
            TelemetryOutbox.acknowledged_at <= cutoff,
        )
    )
    return int(getattr(res, "rowcount", 0) or 0)
