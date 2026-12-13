# syntax=docker/dockerfile:1

# Vintage Story dedicated server and a small web manager.
# 1.22 and newer need the .NET 10 runtime (official Linux server guide).
# A release tag overrides VS_VERSION. See .github/workflows/release.yml.
FROM mcr.microsoft.com/dotnet/runtime:10.0.16-noble

ARG VS_VERSION=1.22.7
ARG VS_CHANNEL=stable

LABEL org.opencontainers.image.title="vintage-server-manager" \
      org.opencontainers.image.description="Vintage Story dedicated server and web manager" \
      org.opencontainers.image.source="https://github.com/jacques-dup/vintage-server-manager" \
      org.opencontainers.image.licenses="MIT"

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        python3 \
        ca-certificates \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

# Server layer stays cached when only the manager changes.
COPY src/fetch-server.py /tmp/fetch-server.py
ENV VS_VERSION=${VS_VERSION} \
    VS_CHANNEL=${VS_CHANNEL}
RUN python3 /tmp/fetch-server.py \
    && rm /tmp/fetch-server.py \
    && chmod -R a+rX /opt/vintagestory

COPY src/supervise.py src/manager.html /opt/vs-manager/
RUN chmod 755 /opt/vs-manager/supervise.py

ENV INSTALL_DIR=/opt/vintagestory \
    DATA_DIR=/data \
    MANAGER_PORT=8790 \
    PYTHONUNBUFFERED=1

WORKDIR /opt/vintagestory
VOLUME ["/data"]
EXPOSE 42420/tcp 42420/udp 8790/tcp

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python3", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('MANAGER_PORT', '8790') + '/healthz', timeout=4)"]

STOPSIGNAL SIGTERM
ENTRYPOINT ["python3", "-u", "/opt/vs-manager/supervise.py"]
