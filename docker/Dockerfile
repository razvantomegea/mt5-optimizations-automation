# PositionRelay MT5 optimizer Wine sandbox.
# Build from the monorepo root:
#   docker build -f packages/position-relay-portfolio-optimizer/docker/Dockerfile \
#     -t ghcr.io/razvantomegea/position-relay-portfolio-optimizer:latest .
#
# Requires amd64. Apple Silicon Docker is unsupported (nested x86_64
# emulation of this Wine+MT5 worker is unreliable).
# Does NOT bake EAs, SetFiles, or Favorites — subscribers mount their own.
# docker/check-image.sh enforces that on every published build.
FROM debian:bookworm-slim

LABEL org.opencontainers.image.description="PositionRelay MT5 optimizer (Wine + Xvfb + heartbeat)" \
      org.opencontainers.image.source="https://github.com/razvantomegea/ea-sync"

ARG TARGETARCH
RUN if [ "$TARGETARCH" != "amd64" ] && [ -n "$TARGETARCH" ]; then \
      echo "ERROR: amd64 only (got ${TARGETARCH})" >&2; exit 1; \
    fi

ENV DEBIAN_FRONTEND=noninteractive \
    WINEPREFIX=/opt/wine-prefix \
    WINEARCH=win64 \
    WINEDLLOVERRIDES=mscoree,mshtml= \
    DISPLAY=:99 \
    MESA_GL_VERSION_OVERRIDE=4.5 \
    LIBGL_ALWAYS_SOFTWARE=1 \
    MT5_HOME=/opt/mt5 \
    WORK_DIR=/opt/optimizer \
    EAS_SRC=/opt/eas \
    DATA_VOLUME=/data \
    PYTHONUNBUFFERED=1

# Pin matches the spike-verified Wine Staging build (see hosted-optimizer-sandbox-spike.md).
ARG WINE_VERSION=11.10~bookworm-1

# WineHQ bookworm repo + Xvfb + Python + process helpers.
RUN dpkg --add-architecture i386 \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      gnupg \
      xz-utils \
      xvfb \
      x11-utils \
      xdotool \
      cabextract \
      unzip \
      procps \
      iproute2 \
      python3 \
      python3-pip \
      python3-venv \
 && mkdir -pm755 /etc/apt/keyrings \
 && curl -fsSL https://dl.winehq.org/wine-builds/winehq.key \
      | gpg --dearmor -o /etc/apt/keyrings/winehq-archive.key \
 && curl -fsSL -o /etc/apt/sources.list.d/winehq-bookworm.sources \
      https://dl.winehq.org/wine-builds/debian/dists/bookworm/winehq-bookworm.sources \
 && apt-get update \
 && apt-get install -y --install-recommends \
      winehq-staging=${WINE_VERSION} \
      wine-staging=${WINE_VERSION} \
      wine-staging-amd64=${WINE_VERSION} \
      wine-staging-i386=${WINE_VERSION} \
 && rm -rf /var/lib/apt/lists/*

# Optional pin: pass --build-arg MT5_SETUP_SHA256=<hex> to fail on stub rotation.
# SKIP_MT5_INSTALL=1 builds a Wine-only image; mount a Windows MT5 tree at /opt/mt5 at runtime.
ARG MT5_SETUP_URL=https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe
ARG MT5_SETUP_SHA256=a879492dd9d7b168d0538edd1c0dc5604ca43dc0951825b3501818e8b18f4c93
ARG SKIP_MT5_INSTALL=0
ENV MT5_SETUP_URL=${MT5_SETUP_URL} \
    MT5_SETUP_SHA256=${MT5_SETUP_SHA256}

COPY packages/position-relay-portfolio-optimizer/docker/install-mt5.sh /usr/local/bin/install-mt5.sh
# Fail the build if MT5 install fails (do not mask with `|| true` on the install step).
RUN chmod +x /usr/local/bin/install-mt5.sh \
 && if [ "$SKIP_MT5_INSTALL" = "1" ]; then \
      mkdir -p /opt/mt5 && echo "Mount a Windows MT5 install at /opt/mt5" > /opt/mt5/README.spike; \
    else \
      Xvfb :99 -screen 0 1280x720x24 -ac +extension GLX +render -noreset & \
      XVFB_PID=$!; \
      sleep 1; \
      /usr/local/bin/install-mt5.sh; \
      status=$?; \
      kill "$XVFB_PID" 2>/dev/null || true; \
      wineserver -k 2>/dev/null || true; \
      exit $status; \
    fi

# Optimizer package (Python). EA sources are NOT baked — mount /data/Experts or /opt/eas at runtime.
COPY packages/position-relay-portfolio-optimizer/requirements.txt /tmp/requirements.txt
RUN pip3 install --break-system-packages --no-cache-dir -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt

COPY packages/position-relay-portfolio-optimizer/ /opt/optimizer/
# Drop local artifacts that must not ship in the image (.dockerignore is the first line of defense).
# reports/ must be a symlink to the volume — never a real directory (entrypoint would skip linking).
RUN rm -rf /opt/optimizer/reports /opt/optimizer/SetFiles /opt/optimizer/.git \
           /opt/optimizer/.env /opt/optimizer/.env.* /opt/optimizer/*.env \
           /opt/optimizer/__pycache__ /opt/optimizer/.pytest_cache /opt/optimizer/docker \
           /opt/optimizer/configs /opt/optimizer/generated_configs \
           /opt/optimizer/robustness_check /opt/optimizer/validate_staging \
           /opt/optimizer/mt5_batch_runs.csv /opt/optimizer/pytest-review-temp-* \
           /opt/optimizer/tests /opt/optimizer/test_*.py /opt/optimizer/conftest.py /opt/optimizer/*.md \
 && find /opt/optimizer \( -name '*.mq5' -o -name '*.mqh' -o -name '*.ex5' -o -name '*.set' \) \
         ! -path /opt/optimizer/mql5/TickPrefetch.mq5 \
         ! -path /opt/optimizer/mql5/SymbolCatalog.mq5 -delete \
 && mkdir -p /data/reports /opt/optimizer/SetFiles \
 && ln -s /data/reports /opt/optimizer/reports

COPY packages/position-relay-portfolio-optimizer/docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh \
 && mkdir -p /data

# Last so a version bump does not invalidate the Wine/MT5 layers. CI passes the release version.
ARG OPTIMIZER_IMAGE_VERSION=dev
LABEL org.opencontainers.image.version="${OPTIMIZER_IMAGE_VERSION}"
ENV OPTIMIZER_IMAGE_VERSION=${OPTIMIZER_IMAGE_VERSION}

VOLUME ["/data"]
WORKDIR /opt/optimizer

# Heartbeat only needs outbound HTTPS to PositionRelay API + broker trade servers.
EXPOSE 3000-3015

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
