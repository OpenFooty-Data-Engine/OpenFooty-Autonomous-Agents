FROM python:3.12-slim

RUN apt-get update \
    && apt-get install --no-install-recommends -y git \
    && rm -rf /var/lib/apt/lists/*

# Both approved target repositories run inside the same credential-free image.
# These are the target CI dependency sets, not packages installed from task/model
# output. The container itself runs with --network none.
RUN python -m pip install --no-cache-dir \
    "pytest>=8.0,<9.0" \
    "ruff>=0.5,<1.0" \
    "jsonschema>=4.23,<5.0" \
    "requests>=2.31,<3.0" \
    "beautifulsoup4>=4.12,<5.0" \
    "streamlit>=1.46,<2.0" \
    "pandas>=2.0,<3.0" \
    "psycopg[binary]>=3.2,<4.0"

RUN mkdir -p /input

WORKDIR /opt/openfooty
COPY openfooty_agents /opt/openfooty/openfooty_agents
ENV PYTHONPATH=/opt/openfooty
ENV PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
