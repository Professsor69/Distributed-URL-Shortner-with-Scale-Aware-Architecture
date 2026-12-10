# ── Stage 1: builder ──────────────────────────────────────────────────────────
# Install all dependencies into /root/.local so they can be copied cleanly
# to the runtime stage without pip cache, build tools, or intermediate layers.
FROM python:3.13-slim AS builder

WORKDIR /build

COPY requirements.txt .
RUN pip install --user --no-cache-dir -r requirements.txt


# ── Stage 2: runtime ──────────────────────────────────────────────────────────
# Minimal image — only the app code and installed packages.
# Final image size: ~180MB (vs ~600MB with a single-stage full build).
FROM python:3.13-slim

LABEL org.opencontainers.image.title="URL Shortener API"
LABEL org.opencontainers.image.description="Distributed URL shortener — FastAPI service"

WORKDIR /app

# Install root CA certificates for TLS connections (TiDB Cloud, Upstash, CloudAMQP, Atlas)
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*

# Copy installed packages from the builder stage (no pip cache included)
COPY --from=builder /root/.local /root/.local

# Copy application source (only what's needed at runtime)
COPY app/ ./app/
COPY dashboard/ ./dashboard/

# Ensure scripts installed by pip are on PATH
ENV PATH=/root/.local/bin:$PATH

# Prevent Python from writing .pyc files and buffering stdout/stderr
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

EXPOSE 8000

# Bind $PORT when deployed to PaaS (e.g. Render), defaulting to 8000 locally.
# WEB_CONCURRENCY defaults to 4 for Phase 5 local load-testing; set to 1 on free tiers.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers ${WEB_CONCURRENCY:-4}"]
