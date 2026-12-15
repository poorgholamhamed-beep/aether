"""Internal sidecar that owns Docker access for the compose stack.

The public API container has no Docker CLI access and no socket mount. When
``SANDBOX_RUNNER_URL`` is set it posts a source string to this internal service,
which applies the fixed ``docker run`` isolation command and returns the result.
This keeps a compromised API process from gaining the host Docker socket: the
runner only accepts source code and cannot be asked to create arbitrary containers.
"""

from __future__ import annotations

import json
import hmac
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.core.config import settings
from app.services.sandbox import SandboxUnavailable, run_python

logger = logging.getLogger("aether.sandbox_runner")

MAX_REQUEST_BYTES = 1024 * 1024


class SandboxRunnerHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib signature
        logger.info("%s - %s", self.address_string(), format % args)

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        if self.path == "/health":
            self._send_json(200, {"status": "ok"})
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        if self.path != "/run":
            self._send_json(404, {"error": "not found"})
            return
        expected_token = settings.sandbox_runner_token
        if not expected_token:
            self._send_json(503, {"error": "runner authentication is not configured"})
            return
        authorization = self.headers.get("Authorization", "")
        if not hmac.compare_digest(authorization, f"Bearer {expected_token}"):
            self._send_json(401, {"error": "unauthorized"})
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._send_json(400, {"error": "missing request body"})
            return
        if length > MAX_REQUEST_BYTES:
            self._send_json(413, {"error": "request body too large"})
            return

        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, {"error": "request body must be JSON"})
            return

        source = payload.get("source") if isinstance(payload, dict) else None
        if not isinstance(source, str):
            self._send_json(422, {"error": "source must be a string"})
            return

        try:
            result = run_python(source)
        except SandboxUnavailable as exc:
            self._send_json(503, {"error": str(exc)})
            return
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("sandbox runner failed")
            self._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})
            return

        self._send_json(
            200,
            {
                "exit_code": result.exit_code,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "timed_out": result.timed_out,
                "duration_ms": result.duration_ms,
            },
        )


class SandboxRunnerServer(ThreadingHTTPServer):
    daemon_threads = True


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    if not settings.sandbox_runner_token:
        raise RuntimeError("SANDBOX_RUNNER_TOKEN must be configured before the runner starts")
    host = os.environ.get("SANDBOX_RUNNER_HOST", "0.0.0.0")
    port = int(os.environ.get("SANDBOX_RUNNER_PORT", "9000"))
    server = SandboxRunnerServer((host, port), SandboxRunnerHandler)
    logger.info("sandbox runner listening on %s:%s", host, port)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":  # pragma: no cover - entrypoint
    main()
