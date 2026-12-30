"""SQLAlchemy 2 engine, session lifecycle, and DB clock helper."""

from __future__ import annotations

import datetime as dt
from collections.abc import Generator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from coldroute.config import get_settings

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def get_engine(database_url: str | None = None) -> Engine:
    global _engine, _session_factory
    if database_url is not None:
        return create_engine(database_url, pool_pre_ping=True, future=True)
    if _engine is None:
        settings = get_settings()
        _engine = create_engine(
            settings.database_url,
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=10,
            future=True,
        )
        _session_factory = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _session_factory
    if _session_factory is None:
        get_engine()
    assert _session_factory is not None
    return _session_factory


def reset_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None


@contextmanager
def session_scope() -> Generator[Session, None, None]:
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def db_now(session: Session) -> dt.datetime:
    """Return authoritative database UTC clock."""
    val: object = session.execute(text("SELECT now() AT TIME ZONE 'UTC'")).scalar_one()
    if isinstance(val, dt.datetime):
        return val.replace(tzinfo=dt.UTC) if val.tzinfo is None else val.astimezone(dt.UTC)
    raise RuntimeError(f"Unexpected db_now value: {val!r}")
