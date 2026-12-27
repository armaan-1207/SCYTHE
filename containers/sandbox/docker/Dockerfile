# Minimal, single-purpose sandbox container: takes a URL, opens it in
# headless Chromium, takes screenshots, extracts telemetry, writes JSON.
# No Xvfb, no VNC, no extension, no persistent API service — this is a
# CLI tool that runs once per invocation and exits. Backend Team's own
# Celery worker/orchestrator container invokes this (via `docker run`
# per job, or `docker exec` against a running instance — see
# ../DOCKER_ARCHITECTURE_IDEATION.md for the two options) and reads the
# output back off a shared Docker volume.
FROM python:3.11-slim@sha256:d53230baf257e695b3d3096b8bfe47bb24ebde171eb74b9d3c5164cf017849cf AS python-runtime

# The existing screenshot contract uses this exact color emoji font.
# Copy only the font and its license from the build stage.
FROM python-runtime AS reference-font
RUN apt-get update && apt-get install -y --no-install-recommends fonts-noto-color-emoji=2.051-0+deb13u1 \
    && echo "dac5c27651082d6c53dab5081f50d2022ddf6877d730fa919cf6a4fc2af22de0  /usr/share/fonts/truetype/noto/NotoColorEmoji.ttf" | sha256sum -c - \
    && rm -rf /var/lib/apt/lists/*

FROM python-runtime AS builder

WORKDIR /app

COPY sandbox/docker/requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
# Note: testing/ and batch evaluation harnesses are deliberately excluded
# from this image so only the single-scan production engine is shipped.

# Non-root, capability-dropped at the docker-compose/run level (see
# docker-compose.yml: cap_drop: ALL). Chromium runs with --no-sandbox to
# match (see phishing_sandbox_scan.py) — its own internal sandbox wants
# capabilities this container deliberately doesn't have; the
# container/non-root-user boundary is the real isolation layer here,
# same tradeoff Playwright's own official Docker images make.
RUN groupadd --gid 10001 sandbox \
    && useradd --uid 10001 --gid sandbox --create-home --shell /bin/bash sandbox \
    && mkdir -p /app/output \
    && chown -R sandbox:sandbox /app

USER sandbox

# Browser binary download happens AFTER switching to the runtime user —
# Playwright caches it under $HOME/.cache/ms-playwright. Downloading it
# as root would put it under /root/.cache, invisible to this container's
# actual runtime user, surfacing as a confusing "Executable doesn't
# exist" error at run time rather than at build time.
RUN playwright install chromium

USER root
RUN python -m pip install --no-cache-dir --upgrade pip==26.2.1 setuptools==84.0.0 wheel==0.48.0 \
    && python -m pip uninstall -y pip

FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS runtime
WORKDIR /app
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    ca-certificates libexpat1 libbz2-1.0 liblzma5 libffi8 libsqlite3-0 libssl3t64 libreadline8t64 libgomp1 libzbar0 \
    fonts-liberation libnss3 libatk-bridge2.0-0t64 libgtk-3-0t64 libgbm1 libasound2t64 libxss1 libxshmfence1 libx11-xcb1 \
    fontconfig fonts-noto-core fonts-noto-cjk \
    && rm -f /usr/bin/pebble \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 sandbox \
    && useradd --uid 10001 --gid sandbox --create-home --shell /bin/bash sandbox \
    && install -d -o sandbox -g sandbox /app/output

COPY --from=builder /usr/local /usr/local
COPY --from=builder --chown=sandbox:sandbox /home/sandbox/.cache/ms-playwright /home/sandbox/.cache/ms-playwright
COPY --from=reference-font /usr/share/fonts/truetype/noto/NotoColorEmoji.ttf /usr/share/fonts/truetype/noto/NotoColorEmoji.ttf
COPY --from=reference-font /usr/share/doc/fonts-noto-color-emoji/copyright /usr/share/doc/scythe-reference-font/copyright

# Preserve grayscale font antialiasing and multilingual glyph coverage.
RUN rm -f /etc/fonts/conf.d/10-sub-pixel-rgb.conf \
    && ln -sf /usr/share/fontconfig/conf.avail/10-sub-pixel-none.conf /etc/fonts/conf.d/10-sub-pixel-none.conf \
    && fc-cache -f \
    && python -c "import subprocess; family=subprocess.check_output(['fc-match','-f','%{family}',':lang=zh-cn'],text=True); assert 'Noto Sans CJK' in family, family"
ENV XDG_CACHE_HOME=/tmp/.cache \
    PLAYWRIGHT_BROWSERS_PATH=/home/sandbox/.cache/ms-playwright
USER sandbox

# Source changes do not invalidate the browser download layer.
COPY --chown=sandbox:sandbox sandbox/backend/ ./sandbox/backend/

# /app/output is the shared-Docker-volume mount point for the
# multi-container pattern — mount your shared volume here, and pass
# --output-dir /app/output on the command line so results land where a
# downstream container (or Backend Team's own orchestrator) expects
# them. See ../DOCKER_ARCHITECTURE_IDEATION.md.
VOLUME ["/app/output"]

ENTRYPOINT ["python", "sandbox/backend/phishing_sandbox_scan.py"]
# No CMD default URL — always pass one explicitly:
#   docker run --rm sandbox:latest https://example.com
#   docker run --rm -v shared_scans:/app/output sandbox:latest \
#       https://example.com --output-dir /app/output
