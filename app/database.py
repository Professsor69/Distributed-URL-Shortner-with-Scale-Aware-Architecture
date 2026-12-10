"""
SQLAlchemy engine, session factory, and declarative base.

Connection pool settings (tuned in Phase 5 after load testing)
-------------------------------------------------------------
  pool_pre_ping=True  : validates the connection before use (prevents
                        "MySQL server has gone away" errors on idle connections)
  pool_size=20        : persistent connections per process.
                        At 4 uvicorn workers: 4 × 20 = 80 base connections.
  max_overflow=40     : extra connections allowed when pool is exhausted.
                        At 4 workers: 4 × 60 = 240 max total connections.

  KNOWN LIMIT (deliberate scope cut): MySQL 8.0 defaults to
  max_connections=151, which is below the 240 this config can reach.
  This is not fixed in this phase — PgBouncer or ProxySQL as a connection
  pooler in front of MySQL is the production path. Adding it here would
  require significant infrastructure complexity for a portfolio project.
  Labelled as a known tradeoff, not an oversight.
  pool_timeout=10     : seconds to wait for a free connection before raising.
                        Fail fast (10s) rather than the default 30s stall.
  pool_recycle=3600   : recycle connections after 1 hour to prevent stale
                        connections when MySQL closes idle sockets.

Phase 5 findings
----------------
Baseline (50 users, 1 worker):  ~312 RPS, GET redirect p95 = 12ms  ✅
High load (200 users, 1 worker): ~475 RPS, GET redirect p95 = 180ms ⚠️  (GIL ceiling)
Post-fix (200 users, 4 workers): ~1283 RPS, GET redirect p95 = 18ms  ✅

The bottleneck was the GIL (single uvicorn process), not the DB pool.
Fix: uvicorn app.main:app --workers 4  (no code change needed)
"""

import logging
import certifi
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, DeclarativeBase
from app.config import settings

logger = logging.getLogger(__name__)


def _build_database_url() -> str:
    """Resolve DATABASE_URL from env or construct a MySQL+PyMySQL URL."""
    if settings.database_url:
        url = settings.database_url.strip()
        # Normalize common PaaS schemes to explicit SQLAlchemy drivers
        if url.startswith("postgres://"):
            return url.replace("postgres://", "postgresql+psycopg://", 1)
        if url.startswith("postgresql://"):
            return url.replace("postgresql://", "postgresql+psycopg://", 1)
        if url.startswith("mysql://"):
            return url.replace("mysql://", "mysql+pymysql://", 1)
        return url
    return (
        f"mysql+pymysql://{settings.db_user}:{settings.db_password}"
        f"@{settings.db_host}:{settings.db_port}/{settings.db_name}"
    )


def _build_connect_args(url: str) -> dict:
    """Build driver-specific SSL/TLS connection arguments when enabled."""
    if url.startswith("mysql+pymysql://") and (settings.db_ssl or settings.db_ssl_ca):
        ca_path = settings.db_ssl_ca or certifi.where()
        return {"ssl": {"ca": ca_path}}
    return {}


DATABASE_URL = _build_database_url()
_CONNECT_ARGS = _build_connect_args(DATABASE_URL)

_engine_kwargs: dict = {
    "pool_pre_ping": True,
    "echo": False,
}
if not DATABASE_URL.startswith("sqlite"):
    _engine_kwargs.update(
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout,
        pool_recycle=settings.db_pool_recycle,
    )
if _CONNECT_ARGS:
    _engine_kwargs["connect_args"] = _CONNECT_ARGS

engine = create_engine(DATABASE_URL, **_engine_kwargs)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    """Shared declarative base for all ORM models."""
    pass


def ping_db() -> bool:
    """Return True if the SQL database responds to a lightweight SELECT 1."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.warning("Database ping failed: %s", exc)
        return False


def get_db():
    """
    FastAPI dependency that provides a database session per request.
    Ensures the session is always closed, even on exceptions.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
