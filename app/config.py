"""
Application configuration loaded from environment variables via pydantic-settings.
All settings have defaults that match the docker-compose.yml dev environment.
"""

from typing import Optional

from pydantic import ConfigDict
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # SQL Database (MySQL by default; set DATABASE_URL for managed MySQL/PostgreSQL)
    database_url: Optional[str] = None
    db_host: str = "localhost"
    db_port: int = 3306
    db_name: str = "urlshortener"
    db_user: str = "root"
    db_password: str = "password"
    db_pool_size: int = 20
    db_max_overflow: int = 40
    db_pool_timeout: int = 10
    db_pool_recycle: int = 3600
    db_ssl: bool = False
    db_ssl_ca: Optional[str] = None

    # Redis (Phase 2) — set REDIS_URL for managed Redis (rediss:// supported)
    redis_url: Optional[str] = None
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_password: Optional[str] = None
    redis_ssl: bool = False
    redis_ttl_seconds: int = 3600  # Default: 1 hour TTL on cached short codes

    # Rate limiting (Phase 3) — sliding window, applied to POST /shorten
    rate_limit_requests: int = 10   # max requests allowed per window
    rate_limit_window_seconds: int = 60  # rolling window size in seconds
    # 0 preserves leftmost X-Forwarded-For; set to 1 behind a single reverse proxy (e.g. Render)
    trusted_proxy_hops: int = 0

    # Async analytics (Phase 4) — RabbitMQ publisher + MongoDB consumer
    rabbitmq_url: str = "amqp://guest:guest@localhost:5672/"  # AMQP connection URL
    mongodb_uri: str = "mongodb://localhost:27017/urlshortener_analytics"  # includes DB name
    analytics_queue: str = "click_events"  # durable queue shared by publisher and worker
    run_embedded_worker: bool = False  # True runs consumer in-process when no separate worker is available

    # The public-facing base URL used when constructing short links in responses
    base_url: str = "http://localhost:8000"

    model_config = ConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


# Single shared instance imported throughout the app
settings = Settings()
