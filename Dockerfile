# Vintage Story dedicated server plus a LAN-only manager.
# 1.22 and newer need the .NET 10 runtime (official Linux server guide).
FROM mcr.microsoft.com/dotnet/runtime:10.0.16-noble

ARG VS_VERSION=1.22.7
ARG VS_CHANNEL=stable

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY fetch-server.py /tmp/fetch-server.py
ENV VS_VERSION=${VS_VERSION} \
    VS_CHANNEL=${VS_CHANNEL}
RUN python3 /tmp/fetch-server.py \
    && rm /tmp/fetch-server.py \
    && chmod -R a+rX /opt/vintagestory

COPY supervise.py manager.html /opt/vs-manager/
RUN chmod 755 /opt/vs-manager/supervise.py

ENV INSTALL_DIR=/opt/vintagestory \
    DATA_DIR=/data \
    MANAGER_PORT=8790 \
    PYTHONUNBUFFERED=1

WORKDIR /opt/vintagestory
VOLUME ["/data"]
EXPOSE 42420/tcp 42420/udp 8790/tcp
STOPSIGNAL SIGTERM
ENTRYPOINT ["python3", "-u", "/opt/vs-manager/supervise.py"]
