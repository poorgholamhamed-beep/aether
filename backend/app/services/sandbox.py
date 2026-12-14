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

import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass

from app.core.config import settings

MAX_OUTPUT_BYTES = 64 * 1024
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


def _decode(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = raw
    if len(text) > MAX_OUTPUT_BYTES:
        return text[:MAX_OUTPUT_BYTES] + "\n[output truncated]"
    return text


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
        completed = subprocess.run(
            cmd,
            input=source.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=resolved_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        _remove_container(docker_binary, container_name)
        return SandboxResult(
            exit_code=None,
            stdout=_decode(exc.stdout),
            stderr=_decode(exc.stderr),
            timed_out=True,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    except OSError as exc:
        raise SandboxUnavailable(f"could not start the sandbox container: {exc}") from exc

    return SandboxResult(
        exit_code=completed.returncode,
        stdout=_decode(completed.stdout),
        stderr=_decode(completed.stderr),
        timed_out=False,
        duration_ms=int((time.monotonic() - started) * 1000),
    )


__all__ = [
    "MAX_OUTPUT_BYTES",
    "SandboxResult",
    "SandboxUnavailable",
    "build_command",
    "run_python",
]
