# Dedicated evaluation image only. Never add OpenCode to the trusted test executor.
# linux/amd64 manifest digest verified from the official Docker Hub python image.
FROM --platform=linux/amd64 python:3.12.16-slim-bookworm@sha256:1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d

LABEL org.opencontainers.image.title="OpenFooty disposable OpenCode evaluation worker" \
      org.opencontainers.image.version="2.5.1" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="https://github.com/anomalyco/opencode" \
      org.opencontainers.image.description="Pinned OpenCode binary; no credentials, integrations, or task checkout baked in."

COPY --chown=65532:65532 opencode /usr/local/bin/opencode
RUN chmod 0555 /usr/local/bin/opencode \
    && test -x /usr/local/bin/opencode \
    && mkdir -p /workspace /tmp/opencode-home \
    && chown 65532:65532 /workspace /tmp/opencode-home \
    && chmod 0700 /tmp/opencode-home

ENV HOME=/tmp/opencode-home \
    XDG_CONFIG_HOME=/tmp/opencode-home/config \
    XDG_CACHE_HOME=/tmp/opencode-home/cache \
    XDG_DATA_HOME=/tmp/opencode-home/data \
    OPENCODE_DISABLE_AUTOUPDATE=true

WORKDIR /workspace
USER 65532:65532

# This image is built and inspected only. Execution is a separate acceptance gate.
ENTRYPOINT ["/usr/local/bin/opencode"]
