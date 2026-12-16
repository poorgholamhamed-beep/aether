# Aether backend image.
# Base manifest digests checked on 2026-12-16:
# https://hub.docker.com/v2/repositories/library/docker/tags/29-cli
# https://hub.docker.com/v2/repositories/library/python/tags/3.12-slim
#
# The application role (`aether_app`) is deliberately NOT the table owner:
# PostgreSQL skips Row Level Security for a table's owner, so running the app as
# the owner would silently disable every isolation policy.
#
# The Docker CLI is included for the internal `sandbox-runner` sidecar (the only
# service that receives the Docker socket). The backend API itself has no socket
# mount and reaches the runner over HTTP when SANDBOX_RUNNER_URL is set.
FROM docker:29-cli@sha256:7033d6e9290fd5ef08d3844decb87257ec87670a62865d5be57f8fa10bbb3a08 AS dockercli

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.lock requirements-vector.lock ./
ARG INSTALL_VECTOR_RETRIEVAL=false
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
    && if [ "$INSTALL_VECTOR_RETRIEVAL" = "true" ]; then \
        pip install --no-cache-dir --require-hashes -r requirements-vector.lock; \
    fi

COPY . .

# Never run as root.
RUN useradd --create-home --uid 10001 aether \
    && mkdir -p /home/aether/.cache/huggingface \
    && chown -R aether:aether /app /home/aether/.cache
USER aether

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
