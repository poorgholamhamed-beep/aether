# Disposable sandbox image for generated Python artifacts.
#
# The API never mounts a host path into this image: source is streamed over
# stdin to `python -`, and the runner applies no-network, read-only, dropped
# capabilities and resource limits at `docker run` time. This image only supplies
# an unprivileged interpreter with Qiskit available.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir "qiskit>=1.0" "qiskit-aer>=0.15"

# The runtime passes --user 10001:10001; creating the account keeps tools that
# look up the current user from failing.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin sandbox

USER 10001:10001
WORKDIR /tmp

CMD ["python", "-"]
