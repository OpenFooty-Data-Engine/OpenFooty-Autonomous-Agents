FROM python:3.12-slim

RUN apt-get update \
    && apt-get install --no-install-recommends -y git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/openfooty
COPY openfooty_agents /opt/openfooty/openfooty_agents
ENV PYTHONPATH=/opt/openfooty
ENV PYTHONDONTWRITEBYTECODE=1
USER 65532:65532

ENTRYPOINT ["python", "-m", "openfooty_agents.execution.isolated_worker"]
