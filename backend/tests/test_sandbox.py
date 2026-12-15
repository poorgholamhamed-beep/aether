"""Sandbox execution tests: isolation controls, fail-closed behavior, API path."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request

import pytest

from app.core.config import settings
from app.services import sandbox, sandbox_runner
from app.services.sandbox import SandboxUnavailable
from tests.conftest import requires_db


def _sandbox_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        probe = subprocess.run(
            ["docker", "image", "inspect", settings.sandbox_image],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


SANDBOX_AVAILABLE = _sandbox_ready()
requires_sandbox = pytest.mark.skipif(
    not SANDBOX_AVAILABLE,
    reason=(
        "sandbox Docker image is not available; build it with "
        "`docker build -t aether-sandbox:latest backend/sandbox`"
    ),
)


@pytest.fixture(scope="module", autouse=True)
def _ensure_schema():
    """Rebuild the schema for this module, independent of test execution order."""
    url = os.environ.get("AETHER_TEST_DATABASE_URL")
    if not url:
        yield
        return

    from sqlalchemy import create_engine

    from app.models import Base
    from tests.db_bootstrap import (
        apply_constraints,
        apply_policies,
        apply_vector_schema,
        try_enable_vector,
    )

    engine = create_engine(url, future=True)
    try_enable_vector(engine)
    with engine.begin() as conn:
        Base.metadata.drop_all(conn)
        Base.metadata.create_all(conn)
    apply_vector_schema(engine)
    apply_policies(engine)
    apply_constraints(engine)
    yield
    engine.dispose()


# --------------------------------------------------------------------------- #
# Pure command construction and refusal
# --------------------------------------------------------------------------- #


def test_sandbox_command_applies_every_isolation_control():
    cmd = sandbox.build_command(
        image="aether-sandbox:latest",
        memory_mb=256,
        cpus=0.5,
        container_name="aether-sandbox-test",
        docker_binary="docker",
    )

    assert cmd[:2] == ["docker", "run"]
    assert cmd[-3:] == ["aether-sandbox:latest", "python", "-"]
    assert "--pull=never" in cmd
    assert "--read-only" in cmd
    assert cmd[cmd.index("--network") + 1] == "none"
    assert cmd[cmd.index("--cap-drop") + 1] == "ALL"
    assert cmd[cmd.index("--security-opt") + 1] == "no-new-privileges:true"
    assert cmd[cmd.index("--user") + 1] == "10001:10001"
    assert cmd[cmd.index("--memory") + 1] == "256m"
    assert cmd[cmd.index("--memory-swap") + 1] == "256m"
    assert cmd[cmd.index("--cpus") + 1] == "0.5"
    assert cmd[cmd.index("--pids-limit") + 1] == "64"
    assert cmd[cmd.index("--ulimit") + 1] == "nofile=64:64"
    tmpfs = cmd[cmd.index("--tmpfs") + 1]
    assert tmpfs.startswith("/tmp:") and "noexec" in tmpfs and "nosuid" in tmpfs and "nodev" in tmpfs
    assert cmd[cmd.index("--workdir") + 1] == "/tmp"
    assert "HOME=/tmp" in cmd


def test_missing_docker_cli_refuses_instead_of_running_on_host():
    with pytest.raises(SandboxUnavailable, match="not installed"):
        sandbox.run_python("print('hello')", docker_binary="aether-missing-docker-binary")


def test_missing_sandbox_image_refuses(monkeypatch):
    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: "docker")

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, b"", b"No such image: aether-sandbox:latest")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    with pytest.raises(SandboxUnavailable, match="not available"):
        sandbox.run_python("print('hello')")


def test_timeout_reports_timeout_and_removes_container(monkeypatch):
    calls = []
    monkeypatch.setattr(sandbox, "_ensure_runtime", lambda *a, **k: None)
    monkeypatch.setattr(
        sandbox,
        "build_command",
        lambda **_kwargs: [
            sys.executable,
            "-c",
            "import sys,time; print('partial out', flush=True); "
            "print('partial err', file=sys.stderr, flush=True); time.sleep(10)",
        ],
    )
    monkeypatch.setattr(sandbox, "_remove_container", lambda *args: calls.append(args))

    result = sandbox.run_python("print('hello')", timeout_seconds=1)

    assert result.timed_out is True
    assert result.exit_code is None
    assert "partial out" in result.stdout
    assert "partial err" in result.stderr
    assert calls


def test_subprocess_output_is_bounded_while_pipes_are_drained(monkeypatch):
    monkeypatch.setattr(sandbox, "_ensure_runtime", lambda *a, **k: None)
    output_size = sandbox.MAX_OUTPUT_BYTES + 100_000
    monkeypatch.setattr(
        sandbox,
        "build_command",
        lambda **_kwargs: [
            sys.executable,
            "-c",
            "import sys; n=int(sys.argv[1]); sys.stdout.write('x'*n); "
            "sys.stderr.write('y'*n)",
            str(output_size),
        ],
    )

    result = sandbox.run_python("ignored")

    assert result.exit_code == 0
    assert result.stdout.endswith("[output truncated]")
    assert result.stderr.endswith("[output truncated]")
    assert (
        len(result.stdout.encode("utf-8")) + len(result.stderr.encode("utf-8"))
        <= sandbox.MAX_OUTPUT_BYTES
    )


def test_concurrent_subprocess_floods_keep_each_response_within_cap(monkeypatch):
    monkeypatch.setattr(sandbox, "_ensure_runtime", lambda *a, **k: None)
    output_size = sandbox.MAX_OUTPUT_BYTES * 3
    monkeypatch.setattr(
        sandbox,
        "build_command",
        lambda **_kwargs: [
            sys.executable,
            "-c",
            "import sys; n=int(sys.argv[1]); sys.stdout.write('x'*n); "
            "sys.stderr.write('y'*n)",
            str(output_size),
        ],
    )
    results = []
    workers = [threading.Thread(target=lambda: results.append(sandbox.run_python("ignored"))) for _ in range(3)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)

    assert all(not worker.is_alive() for worker in workers)
    assert len(results) == 3
    for result in results:
        assert result.exit_code == 0
        assert len(result.stdout.encode("utf-8")) + len(result.stderr.encode("utf-8")) <= sandbox.MAX_OUTPUT_BYTES


def test_execute_python_delegates_to_runner_sidecar(monkeypatch):
    seen = {}
    monkeypatch.setattr(settings, "sandbox_runner_token", "test-sandbox-runner-token")

    def fake_run_python(source):
        seen["source"] = source
        return sandbox.SandboxResult(
            exit_code=0, stdout="from runner", stderr="", timed_out=False, duration_ms=7
        )

    monkeypatch.setattr(sandbox_runner, "run_python", fake_run_python)
    server = sandbox_runner.SandboxRunnerServer(
        ("127.0.0.1", 0), sandbox_runner.SandboxRunnerHandler
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = sandbox.execute_python(
            "print('delegated')",
            runner_url=f"http://127.0.0.1:{server.server_address[1]}",
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert seen["source"] == "print('delegated')"
    assert result.exit_code == 0
    assert result.stdout == "from runner"
    assert result.duration_ms == 7


def test_runner_rejects_missing_and_invalid_bearer_tokens(monkeypatch):
    monkeypatch.setattr(settings, "sandbox_runner_token", "expected-sandbox-runner-token")
    monkeypatch.setattr(
        sandbox_runner,
        "run_python",
        lambda *_args: pytest.fail("unauthorized source reached the sandbox"),
    )
    server = sandbox_runner.SandboxRunnerServer(
        ("127.0.0.1", 0), sandbox_runner.SandboxRunnerHandler
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/run"
        for authorization in (None, "Bearer wrong-token"):
            headers = {"Content-Type": "application/json"}
            if authorization:
                headers["Authorization"] = authorization
            request = urllib.request.Request(
                url, data=b'{"source":"print(1)"}', headers=headers, method="POST"
            )
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(request, timeout=2)
            assert error.value.code == 401
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_client_refuses_runner_call_when_token_is_missing(monkeypatch):
    monkeypatch.setattr(settings, "sandbox_runner_token", None)
    monkeypatch.setattr(
        sandbox.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: pytest.fail("client attempted unauthenticated runner access"),
    )

    with pytest.raises(SandboxUnavailable, match="authentication token is not configured"):
        sandbox.execute_python("print('x')", runner_url="http://127.0.0.1:9")


def test_unreachable_runner_fails_closed(monkeypatch):
    monkeypatch.setattr(settings, "sandbox_runner_token", "test-sandbox-runner-token")

    def fake_urlopen(*_args, **_kwargs):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(sandbox.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(SandboxUnavailable, match="unavailable"):
        sandbox.execute_python("print('x')", runner_url="http://127.0.0.1:9")


# --------------------------------------------------------------------------- #
# Real container execution (skipped when Docker/image is unavailable)
# --------------------------------------------------------------------------- #


@requires_sandbox
def test_sandbox_executes_python_and_imports_qiskit():
    result = sandbox.run_python(
        "import os\n"
        "import qiskit\n"
        "from qiskit_aer import AerSimulator\n"
        "print('uid', os.getuid())\n"
        "print('qiskit', qiskit.__version__)\n"
        "assert AerSimulator() is not None\n"
    )
    assert result.exit_code == 0, result.stderr
    assert not result.timed_out
    assert "uid 10001" in result.stdout
    assert "qiskit" in result.stdout


@requires_sandbox
def test_sandbox_blocks_network_and_root_writes_but_allows_tmp():
    source = """
import socket

try:
    socket.create_connection(("1.1.1.1", 53), timeout=2)
    print("network-open")
except OSError:
    print("network-blocked")

try:
    with open("/aether-should-not-write", "w") as fh:
        fh.write("x")
    print("root-writable")
except OSError:
    print("root-readonly")

try:
    with open("/tmp/aether-ok", "w") as fh:
        fh.write("x")
    print("tmp-writable")
except OSError:
    print("tmp-blocked")
"""
    result = sandbox.run_python(source)
    assert result.exit_code == 0, result.stderr
    assert "network-blocked" in result.stdout
    assert "root-readonly" in result.stdout
    assert "tmp-writable" in result.stdout


@requires_sandbox
def test_sandbox_enforces_wall_clock_timeout():
    result = sandbox.run_python("while True:\n    pass\n", timeout_seconds=1)
    assert result.timed_out is True
    assert result.exit_code is None
    assert result.duration_ms < 10000


@requires_sandbox
def test_sandbox_reports_nonzero_exit_code():
    result = sandbox.run_python("print('before failure')\nraise SystemExit(3)\n")
    assert result.exit_code == 3
    assert result.timed_out is False
    assert "before failure" in result.stdout


# --------------------------------------------------------------------------- #
# API path
# --------------------------------------------------------------------------- #


def _create_artifact(client, account):
    conversation_id = client.post(
        "/api/v1/assistant/conversations", json={}, headers=account["headers"]
    ).json()["id"]
    saved = client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/artifacts",
        json={"source": "print('hello from artifact')\n"},
        headers=account["headers"],
    )
    assert saved.status_code == 201, saved.text
    return conversation_id, saved.json()["id"]


@requires_db
@requires_sandbox
def test_artifact_execution_validates_in_sandbox(client, register):
    account = register()
    conversation_id, artifact_id = _create_artifact(client, account)
    base = f"/api/v1/assistant/conversations/{conversation_id}/artifacts/{artifact_id}"

    before = client.get(base, headers=account["headers"])
    assert before.status_code == 200
    assert before.json()["validation_status"] == "unvalidated"

    executed = client.post(f"{base}/execute", headers=account["headers"])
    assert executed.status_code == 200, executed.text
    body = executed.json()
    assert body["validation_status"] == "validated"
    assert body["exit_code"] == 0
    assert "hello from artifact" in body["stdout"]
    assert body["timed_out"] is False

    after = client.get(base, headers=account["headers"])
    assert after.json()["validation_status"] == "validated"


@requires_db
@requires_sandbox
def test_artifact_execution_marks_failed_code_failed(client, register):
    account = register()
    conversation_id = client.post(
        "/api/v1/assistant/conversations", json={}, headers=account["headers"]
    ).json()["id"]
    saved = client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/artifacts",
        json={"source": "raise SystemExit(3)\n"},
        headers=account["headers"],
    ).json()

    executed = client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/artifacts/{saved['id']}/execute",
        headers=account["headers"],
    )
    assert executed.status_code == 200, executed.text
    body = executed.json()
    assert body["validation_status"] == "failed"
    assert body["exit_code"] == 3


@requires_db
def test_artifact_execution_is_tenant_scoped(client, register):
    owner = register()
    stranger = register()
    conversation_id, artifact_id = _create_artifact(client, owner)

    stolen = client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/artifacts/{artifact_id}/execute",
        headers=stranger["headers"],
    )
    assert stolen.status_code == 404
    assert (
        client.get(
            f"/api/v1/assistant/conversations/{conversation_id}/artifacts/{artifact_id}",
            headers=stranger["headers"],
        ).status_code
        == 404
    )


@requires_db
def test_artifact_execution_fails_closed_when_sandbox_unavailable(client, register, monkeypatch):
    account = register()
    conversation_id, artifact_id = _create_artifact(client, account)
    base = f"/api/v1/assistant/conversations/{conversation_id}/artifacts/{artifact_id}"

    def unavailable(*_args, **_kwargs):
        raise SandboxUnavailable("Docker daemon is unavailable")

    monkeypatch.setattr("app.api.assistant.execute_python", unavailable)

    response = client.post(f"{base}/execute", headers=account["headers"])
    assert response.status_code == 503
    detail = client.get(base, headers=account["headers"]).json()
    assert detail["validation_status"] == "unvalidated"
