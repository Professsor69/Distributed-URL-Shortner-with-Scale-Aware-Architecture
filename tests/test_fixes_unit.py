"""
Unit tests verifying deployment readiness fixes, route precedence,
cache-HIT expiry enforcement, health checks, and proxy IP extraction.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db


def _make_sqlite_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)


class TestRoutePrecedence:
    def test_root_and_dashboard_redirect_before_short_code_catchall(self):
        from app.main import app

        engine, testing_session = _make_sqlite_session_factory()

        def override_get_db():
            db = testing_session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        try:
            with patch("app.main.Base.metadata.create_all"):
                with TestClient(app) as client:
                    root_resp = client.get("/", follow_redirects=False)
                    assert root_resp.status_code == 307
                    assert root_resp.headers["location"] == "/dashboard/"

                    dash_resp = client.get("/dashboard", follow_redirects=False)
                    assert dash_resp.status_code == 307
                    assert dash_resp.headers["location"] == "/dashboard/"

                    dash_page = client.get("/dashboard/")
                    assert dash_page.status_code == 200
                    assert "URL Shortener Analytics" in dash_page.text
        finally:
            app.dependency_overrides.clear()
            engine.dispose()


class TestHealthCheck:
    def test_health_returns_200_when_db_and_redis_up(self):
        from app.main import app

        with (
            patch("app.main.Base.metadata.create_all"),
            patch("app.routers.metrics.ping", return_value=True),
            patch("app.routers.metrics.ping_db", return_value=True),
            TestClient(app) as client,
        ):
            resp = client.get("/metrics/health")
            assert resp.status_code == 200
            assert resp.json() == {
                "status": "healthy",
                "database": "up",
                "redis": "up",
            }

    def test_health_returns_503_when_db_down(self):
        from app.main import app

        with (
            patch("app.main.Base.metadata.create_all"),
            patch("app.routers.metrics.ping", return_value=True),
            patch("app.routers.metrics.ping_db", return_value=False),
            TestClient(app) as client,
        ):
            resp = client.get("/metrics/health")
            assert resp.status_code == 503
            body = resp.json()
            assert body["database"] == "down"
            assert body["redis"] == "up"


class TestExpiryAndCacheFixes:
    def test_cache_hit_enforces_expiry_and_evicts(self):
        from app.main import app

        expired_iso = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        cached_payload = {
            "id": 1,
            "url": "https://expired.example.com",
            "expires_at": expired_iso,
        }

        engine, testing_session = _make_sqlite_session_factory()

        def override_get_db():
            db = testing_session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        try:
            with (
                patch("app.main.Base.metadata.create_all"),
                patch("app.routers.url.url_cache.get_cached_url", return_value=cached_payload),
                patch("app.routers.url.url_cache.delete_cached_url") as mock_del,
                TestClient(app) as client,
            ):
                resp = client.get("/000001", follow_redirects=False)
                assert resp.status_code == 410
                mock_del.assert_called_once_with("000001")
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    def test_cache_ttl_is_capped_by_expires_at(self):
        from app.routers.url import _cache_url_if_active

        soon = datetime.now(timezone.utc) + timedelta(seconds=45)
        with patch("app.routers.url.url_cache.set_cached_url") as mock_set:
            _cache_url_if_active("000001", 1, "https://example.com", soon)
            kwargs = mock_set.call_args.kwargs
            assert 1 <= kwargs["ttl_seconds"] <= 45
            assert kwargs["expires_at"] is not None

    def test_reshorterning_expired_url_reactivates_it(self):
        from app.crud import create_short_url

        engine, testing_session = _make_sqlite_session_factory()
        db = testing_session()
        try:
            past = datetime.now(timezone.utc) - timedelta(hours=1)
            first, created1 = create_short_url(db, "https://reactivate.example.com", expires_at=past)
            assert created1 is True
            assert first.expires_at is not None

            second, created2 = create_short_url(db, "https://reactivate.example.com", expires_at=None)
            assert created2 is False
            assert second.id == first.id
            assert second.expires_at is None
        finally:
            db.close()
            engine.dispose()


class TestConfigAndProxyHelpers:
    def test_build_database_url_normalizes_paas_schemes(self):
        from app.database import _build_database_url

        with patch.object(settings, "database_url", "postgres://u:p@host:5432/db"):
            assert _build_database_url() == "postgresql+psycopg://u:p@host:5432/db"

        with patch.object(settings, "database_url", "mysql://u:p@host:3306/db"):
            assert _build_database_url() == "mysql+pymysql://u:p@host:3306/db"

    def test_redis_get_client_uses_redis_url_when_configured(self):
        import app.cache as cache_mod

        original_client = cache_mod._client
        cache_mod._client = None
        try:
            with (
                patch.object(settings, "redis_url", "rediss://:secret@redis.example.com:6379/0"),
                patch("app.cache.redis.from_url") as mock_from_url,
            ):
                cache_mod.get_client()
                mock_from_url.assert_called_once()
                assert mock_from_url.call_args[0][0] == "rediss://:secret@redis.example.com:6379/0"
        finally:
            cache_mod._client = original_client

    def test_get_client_ip_respects_trusted_proxy_hops(self):
        from app.limiter import get_client_ip

        req = MagicMock()
        req.headers.get.return_value = "1.2.3.4, 198.51.100.7"
        req.client.host = "10.0.0.1"

        with patch.object(settings, "trusted_proxy_hops", 1):
            assert get_client_ip(req) == "198.51.100.7"

    def test_build_connect_args_uses_certifi_when_db_ssl_enabled(self):
        import certifi
        from app.database import _build_connect_args

        with (
            patch.object(settings, "db_ssl", True),
            patch.object(settings, "db_ssl_ca", None),
        ):
            args = _build_connect_args("mysql+pymysql://u:p@gateway01.tidbcloud.com:4000/test")
            assert args == {"ssl": {"ca": certifi.where()}}
