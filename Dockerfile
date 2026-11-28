# syntax=docker/dockerfile:1
# Pinned tag (was python:latest). CI should also pin the digest (@sha256:...) and bump it via Renovate.
# bookworm, not the default trixie: trixie-slim dropped tzdata, which zoneinfo needs (checked below).
FROM python:3.13.5-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HEALTH_PORT=8080

WORKDIR /app

# Fail the build if Asia/Kolkata can't be loaded: every compliance check runs on IST.
RUN python -c "from zoneinfo import ZoneInfo; ZoneInfo('Asia/Kolkata')" \
 && groupadd --system --gid 10001 pacer \
 && useradd --system --uid 10001 --gid pacer --no-create-home --shell /usr/sbin/nologin pacer

# The service is stdlib-only; requirements.txt holds pytest (tests only), so nothing to install.
# Only the service code is copied (was `COPY . .`, which shipped .env, tests, sim and .git).
COPY pacer/ ./pacer/

USER 10001:10001

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-m", "pacer.health"]

STOPSIGNAL SIGTERM
CMD ["python", "-m", "pacer.main"]
