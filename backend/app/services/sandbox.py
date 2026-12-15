"""Run generated Python artifacts in a disposable, locked-down container.

The sandbox is deliberately **fail-closed**: if Docker or the configured image is
not available, ``run_python`` raises ``SandboxUnavailable`` and the API returns
503. There is no ``subprocess`` fallback on the host and no execution outside the
container boundary.

Isolation is applied by the runner on every invocation:

- ``--network none`` — no network namespace connectivity;
- ``--read-only`` root filesystem with a small ``noexec`` tmpfs at ``/tmp``;
- ``--cap-drop ALL`` and ``no-new-privileges``;
- non-root ``--user 10001:10001``;
- memory, swap, CPU and PID limits plus a wall-clock timeout.

Source is passed to ``python -`` on stdin, so no host file is ever mounted into
the container.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass

from app.core.config import settings

MAX_OUTPUT_BYTES = 64 * 1024
OUTPUT_TRUNCATION_MARKER = "\n[output truncated]"
OUTPUT_TRUNCATION_MARKER_BYTES = len(OUTPUT_TRUNCATION_MARKER.encode("utf-8"))
STREAM_OUTPUT_BYTES = (MAX_OUTPUT_BYTES - 2 * OUTPUT_TRUNCATION_MARKER_BYTES) // 2
PROBE_TIMEOUT_SECONDS = 10
SANDBOX_USER = "10001:10001"


class SandboxUnavailable(RuntimeError):
    """No usable container runtime/image: execution must be refused."""


@dataclass(frozen=True)
class SandboxResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    duration_ms: int

    @property
    def passed(self) -> bool:
        return not self.timed_out and self.exit_code == 0


def build_command(
    *,
    image: str,
    memory_mb: int,
    cpus: float,
    container_name: str,
    docker_binary: str = "docker",
) -> list[str]:
    """Build the exact ``docker run`` command with every isolation control."""
    return [
        docker_binary,
        "run",
        "--rm",
        "--name",
        container_name,
        "--interactive",
        "--pull=never",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--user",
        SANDBOX_USER,
        "--memory",
        f"{memory_mb}m",
        "--memory-swap",
        f"{memory_mb}m",
        "--cpus",
        f"{cpus:g}",
        "--pids-limit",
        "64",
        "--ulimit",
        "nofile=64:64",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=64m",
        "--workdir",
        "/tmp",
        "--env",
        "HOME=/tmp",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
        image,
        "python",
        "-",
    ]


def _ensure_runtime(docker_binary: str, image: str) -> None:
    if shutil.which(docker_binary) is None:
        raise SandboxUnavailable(
            f"the Docker CLI ({docker_binary!r}) is not installed; refusing to run code outside a sandbox"
        )
    try:
        probe = subprocess.run(
            [docker_binary, "image", "inspect", image],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxUnavailable(f"could not reach the Docker daemon: {exc}") from exc

    if probe.returncode != 0:
        detail = _decode(getattr(probe, "stderr", None)).strip().splitlines()
        reason = detail[-1] if detail else "image or daemon unavailable"
        raise SandboxUnavailable(
            f"sandbox image {image!r} is not available ({reason}); "
            "build it with `docker build -t aether-sandbox:latest backend/sandbox`"
        )


def _remove_container(docker_binary: str, container_name: str) -> None:
    """Best-effort cleanup after a wall-clock timeout."""
    try:
        subprocess.run(
            [docker_binary, "rm", "--force", container_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):  # pragma: no cover - cleanup only
        pass


def _decode(raw: bytes | str | None, *, truncated: bool = False) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = raw
    byte_limit = STREAM_OUTPUT_BYTES - (
        OUTPUT_TRUNCATION_MARKER_BYTES if truncated else 0
    )
    encoded = text.encode("utf-8")
    if len(encoded) > byte_limit:
        text = encoded[:byte_limit].decode("utf-8", errors="ignore")
        truncated = True
        byte_limit = STREAM_OUTPUT_BYTES - OUTPUT_TRUNCATION_MARKER_BYTES
        encoded = text.encode("utf-8")
        if len(encoded) > byte_limit:
            text = encoded[:byte_limit].decode("utf-8", errors="ignore")
    return text + (OUTPUT_TRUNCATION_MARKER if truncated else "")


def _drain_bounded(pipe, target: bytearray, truncated: dict[str, bool], key: str) -> None:
    """Drain a pipe fully while retaining at most its share of the output budget."""
    while True:
        chunk = pipe.read(8192)
        if not chunk:
            return
        remaining = STREAM_OUTPUT_BYTES - len(target)
        if remaining > 0:
            target.extend(chunk[:remaining])
        if len(chunk) > remaining:
            truncated[key] = True


def _run_bounded(
    cmd: list[str], source: bytes, timeout_seconds: int, docker_binary: str, container_name: str
) -> tuple[int | None, str, str, bool]:
    """Run a child process with bounded output buffers and a wall-clock timeout."""
    process = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    stdout = bytearray()
    stderr = bytearray()
    truncated = {"stdout": False, "stderr": False}
    readers = [
        threading.Thread(target=_drain_bounded, args=(process.stdout, stdout, truncated, "stdout"), daemon=True),
        threading.Thread(target=_drain_bounded, args=(process.stderr, stderr, truncated, "stderr"), daemon=True),
    ]
    for reader in readers:
        reader.start()

    def write_input() -> None:
        try:
            if process.stdin is not None:
                process.stdin.write(source)
                process.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    writer = threading.Thread(target=write_input, daemon=True)
    writer.start()
    timed_out = False
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        _remove_container(docker_binary, container_name)
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    writer.join(timeout=1)
    for reader in readers:
        reader.join(timeout=2)
    return (
        None if timed_out else process.returncode,
        _decode(bytes(stdout), truncated=truncated["stdout"]),
        _decode(bytes(stderr), truncated=truncated["stderr"]),
        timed_out,
    )


def run_python(
    source: str,
    *,
    image: str | None = None,
    timeout_seconds: int | None = None,
    memory_mb: int | None = None,
    cpus: float | None = None,
    docker_binary: str = "docker",
) -> SandboxResult:
    """Execute ``source`` as Python inside a fresh sandbox container.

    Raises ``SandboxUnavailable`` when Docker or the image cannot be used. A
    successful call reflects the container's exit status; failure of the code
    itself is a normal ``SandboxResult`` with a non-zero exit code or timeout.
    """
    resolved_image = image or settings.sandbox_image
    resolved_timeout = timeout_seconds or settings.sandbox_timeout_seconds
    resolved_memory = memory_mb or settings.sandbox_memory_mb
    resolved_cpus = cpus or settings.sandbox_cpus

    _ensure_runtime(docker_binary, resolved_image)

    container_name = f"aether-sandbox-{uuid.uuid4().hex[:12]}"
    cmd = build_command(
        image=resolved_image,
        memory_mb=resolved_memory,
        cpus=resolved_cpus,
        container_name=container_name,
        docker_binary=docker_binary,
    )
    started = time.monotonic()
    try:
        exit_code, stdout, stderr, timed_out = _run_bounded(
            cmd, source.encode("utf-8"), resolved_timeout, docker_binary, container_name
        )
    except OSError as exc:
        raise SandboxUnavailable(f"could not start the sandbox container: {exc}") from exc
    if timed_out:
        return SandboxResult(
            exit_code=None,
            stdout=stdout,
            stderr=stderr,
            timed_out=True,
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    return SandboxResult(
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        duration_ms=int((time.monotonic() - started) * 1000),
    )


def _result_from_payload(payload: dict) -> SandboxResult:
    exit_code = payload.get("exit_code")
    if exit_code is not None and (
        isinstance(exit_code, bool) or not isinstance(exit_code, int)
    ):
        raise ValueError("exit_code must be an integer or null")
    duration_ms = payload.get("duration_ms")
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, int):
        raise ValueError("duration_ms must be an integer")
    return SandboxResult(
        exit_code=exit_code,
        stdout=str(payload.get("stdout") or ""),
        stderr=str(payload.get("stderr") or ""),
        timed_out=bool(payload.get("timed_out")),
        duration_ms=duration_ms,
    )


def execute_python(
    source: str,
    *,
    runner_url: str | None = None,
    image: str | None = None,
    timeout_seconds: int | None = None,
    memory_mb: int | None = None,
    cpus: float | None = None,
    docker_binary: str = "docker",
) -> SandboxResult:
    """Execute source locally through Docker, or through the configured runner.

    The compose stack sets ``SANDBOX_RUNNER_URL`` so the API process never needs
    the Docker socket; host development leaves it unset and runs Docker directly.
    A runner that cannot be reached is treated exactly like an unavailable local
    Docker daemon: fail closed with ``SandboxUnavailable``.
    """
    resolved_url = settings.sandbox_runner_url if runner_url is None else runner_url
    if not resolved_url:
        return run_python(
            source,
            image=image,
            timeout_seconds=timeout_seconds,
            memory_mb=memory_mb,
            cpus=cpus,
            docker_binary=docker_binary,
        )

    runner_token = settings.sandbox_runner_token
    if not runner_token:
        raise SandboxUnavailable(
            "sandbox runner authentication token is not configured; refusing unauthenticated execution"
        )
    resolved_timeout = timeout_seconds or settings.sandbox_timeout_seconds
    request = urllib.request.Request(
        resolved_url.rstrip("/") + "/run",
        data=json.dumps({"source": source}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {runner_token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=resolved_timeout + 15) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = _decode(exc.read()).strip()
        try:
            parsed = json.loads(detail)
            if isinstance(parsed, dict) and parsed.get("error"):
                detail = str(parsed["error"])
        except (TypeError, ValueError):
            pass
        raise SandboxUnavailable(
            f"sandbox runner refused execution (HTTP {exc.code}): {detail or 'no detail'}"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise SandboxUnavailable(f"sandbox runner is unavailable: {exc}") from exc

    try:
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("runner response is not an object")
        return _result_from_payload(payload)
    except (UnicodeDecodeError, TypeError, ValueError) as exc:
        raise SandboxUnavailable(f"sandbox runner returned an invalid result: {exc}") from exc


__all__ = [
    "MAX_OUTPUT_BYTES",
    "SandboxResult",
    "SandboxUnavailable",
    "build_command",
    "execute_python",
    "run_python",
]
