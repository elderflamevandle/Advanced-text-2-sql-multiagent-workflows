# syntax=docker/dockerfile:1
# API image for the text-to-SQL service (FastAPI + LangGraph).
#
#   docker build -t text2sql-api .
#   docker build -t text2sql-api --build-arg EXTRAS=service,postgresql,mysql,vector .
#
# The vector extra (sentence-transformers, chromadb, pinecone) is left out by default: it
# adds several GB (PyTorch). Without it the schema linker passes the full schema to the
# planner instead of a retrieved subset.
#
# Pinning the base image
# ----------------------
# BASE_IMAGE is a tag, which is a moving target. For a reproducible or audited build,
# resolve the digest once and build with it:
#   docker buildx imagetools inspect python:3.12-slim-bookworm --format '{{.Manifest.Digest}}'
#   docker build --build-arg BASE_IMAGE=python:3.12-slim-bookworm@sha256:<digest> .
# The Helm chart takes an image digest the same way (image.digest).
ARG BASE_IMAGE=python:3.12-slim-bookworm

# --------------------------------------------------------------------------- builder
# Dependencies are installed into a virtual environment here, so the final image gets the
# environment and the source and nothing else: no pip cache, no wheels, no build output.
# No compiler is needed at any point -- every driver ships as a wheel (psycopg[binary],
# psycopg2-binary, mysql-connector-python) -- so there is no toolchain to leave behind.
#
# Layer caching: the install layer is invalidated by any source change, because the
# project is installed in editable mode from its own pyproject.toml. That is deliberate:
# the code reads config/*.yaml relative to the source tree, so the project has to live at
# /app rather than in site-packages. The BuildKit pip cache mount below means a rebuild
# re-resolves but re-downloads nothing.
FROM ${BASE_IMAGE} AS builder

ARG EXTRAS=service,postgresql,mysql
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

WORKDIR /app
COPY . .
RUN python -m venv /opt/venv
RUN --mount=type=cache,target=/root/.cache/pip \
    /opt/venv/bin/pip install -e ".[${EXTRAS}]"

# --------------------------------------------------------------------------- runtime
FROM ${BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app \
    PATH=/opt/venv/bin:$PATH \
    VIRTUAL_ENV=/opt/venv

WORKDIR /app

# Run as an unprivileged user. It owns only the directory for local state (.t2s holds the
# SQLite metadata/checkpoint files when no external database is configured) and its home
# (model and Chroma caches when the vector extra is installed). Create the user before
# copying so the COPY can set ownership in one layer.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin app

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder --chown=app:app /app /app
RUN mkdir -p /app/.t2s && chown app:app /app/.t2s

USER app

EXPOSE 8000

# python:slim has no curl; use the interpreter that is already there.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"]

CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
