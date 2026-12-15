# Disposable sandbox image for generated Python artifacts.
# Base manifest digest checked on 2026-12-16:
# https://hub.docker.com/v2/repositories/library/python/tags/3.12-slim
#
# The API never mounts a host path into this image: source is streamed over
# stdin to `python -`, and the runner applies no-network, read-only, dropped
# capabilities and resource limits at `docker run` time. This image only supplies
# an unprivileged interpreter with Qiskit available.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

# The runtime passes --user 10001:10001; creating the account keeps tools that
# look up the current user from failing.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin sandbox

USER 10001:10001
WORKDIR /tmp

CMD ["python", "-"]
