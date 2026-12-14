# Aether backend image.
#
# The application role (`aether_app`) is deliberately NOT the table owner:
# PostgreSQL skips Row Level Security for a table's owner, so running the app as
# the owner would silently disable every isolation policy.
#
# The Docker CLI is included for the internal `sandbox-runner` sidecar (the only
# service that receives the Docker socket). The backend API itself has no socket
# mount and reaches the runner over HTTP when SANDBOX_RUNNER_URL is set.
FROM docker:29-cli AS dockercli

FROM python:3.12-slim

COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Never run as root.
RUN useradd --create-home --uid 10001 aether \
    && chown -R aether:aether /app
USER aether

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
