"""Fixed functional and isolation-control fixtures for Sprint 5 AC-26."""

import os
from io import BytesIO
from threading import Barrier
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest

from app.execution import runner, source_runner, ssrf
from app.execution.redaction import redact_record


def test_outbound_connection_uses_validated_address_and_original_identity(monkeypatch):
    monkeypatch.setattr(ssrf, "_resolve", lambda host, port: ["8.8.8.8"])
    observed = []

    def handle(request):
        observed.append((request.url.host, request.headers["Host"], request.extensions["sni_hostname"]))
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        response = ssrf.send_checked(client, "GET", "https://demo.example/health")
    assert observed == [("8.8.8.8", "demo.example", "demo.example")]
    assert response.url.host == "demo.example"


def test_redirect_is_checked_before_contact_and_write_is_not_replayed(monkeypatch):
    client_class = httpx.Client
    requests = []

    def resolve(host, port):
        return ["8.8.8.8"] if host == "demo.example" else ["127.0.0.1"]

    def handle(request):
        requests.append(request.method)
        return httpx.Response(307, headers={"Location": "https://denied.example/next"})

    monkeypatch.setattr(ssrf, "_resolve", resolve)
    monkeypatch.setattr(runner.httpx, "Client", lambda **kwargs: client_class(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    _, _, error, _ = runner._http_transport({"method": "GET", "url": "https://demo.example/start"})
    assert error == "ssrf_redirect"
    status, _, error, _ = runner._http_transport({"method": "POST", "url": "https://demo.example/start"})[:4]
    assert status == 307 and error is None
    assert requests == ["GET", "POST"]


def test_evidence_masks_credentials_without_changing_live_outcome():
    evidence = {
        "request": {
            "url": "https://demo.example/?api_key=sample-key&page=2",
            "headers": {"Authorization": "test-credential", "Accept": "application/json"},
            "body": {"password": "sample-password", "name": "demo"},
        },
        "response_body": '{"access_token":"sample-token","items":[]}',
        "assertion_results": [{"expected": "sample-token", "actual": "sample-token", "passed": True}],
    }
    masked = redact_record(evidence, [{"path": "access_token"}])
    assert masked["request"]["headers"] == {"Authorization": "***", "Accept": "application/json"}
    assert masked["request"]["body"] == {"password": "***", "name": "demo"}
    assert "sample-key" not in masked["request"]["url"] and "page=2" in masked["request"]["url"]
    assert "sample-token" not in masked["response_body"]
    assert masked["assertion_results"] == [{"expected": "***", "actual": "***", "passed": True}]
    assert "sample-token" in evidence["response_body"]


def _case(index):
    return SimpleNamespace(
        method="GET", relative_path=f"/items/{index}", dependencies=[], extract=[], timeout_seconds=1,
        headers={}, query={}, path_params={}, body=None, assertions=[{"type": "statusCode", "expected": 200}],
    )


def test_read_concurrency_processes_five_in_parallel_and_preserves_order():
    rendezvous = Barrier(5, timeout=5)

    def sender(request):
        rendezvous.wait()
        return 200, "{}", None, None

    results = runner._execute_read_batch("http://127.0.0.1:8001", [_case(i) for i in range(6)], 1, {}, sender)
    assert list(results) == [1, 2, 3, 4, 5]
    assert [item["request"]["url"].rsplit("/", 1)[-1] for item in results.values()] == list("01234")
    assert all(item["status"] == "passed" for item in results.values())


def test_read_timeout_retries_once_and_keeps_timeout_result():
    calls = []

    def sender(request):
        calls.append(request["timeout"])
        return None, "", "timeout", "请求超时"

    result = runner._execute_with_retry("http://127.0.0.1:8001", _case(0), sender)
    assert calls == [1, 1]
    assert (result["status"], result["attempt_count"], result["error_class"]) == ("execution_error", 2, "timeout")


def test_source_sandbox_applies_isolation_and_cleans_up_after_timeout(monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[1] == "wait":
            assert kwargs["timeout"] == 35
            raise source_runner.subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(source_runner.subprocess, "run", fake_run)
    status, _, coverage = source_runner.execute_source_test(b"fixture", "def test_ok(): assert 1 == 1")
    start, wait, cleanup = calls
    for key, value in {"--network": "none", "--user": "10001:10001", "--cap-drop": "ALL"}.items():
        assert start[start.index(key) + 1] == value
    assert "--read-only" in start and "--pids-limit" in start
    assert start[start.index("--mount") + 1].endswith("target=/input,readonly")
    assert cleanup == ["docker", "rm", "-f", wait[2]]
    assert status == 124 and coverage["status"] == "unavailable"


@pytest.mark.skipif(os.environ.get("ZHITEST_TEST_DOCKER") != "1", reason="需要本地隔离执行镜像")
def test_source_sandbox_runs_benign_fixture_with_non_root_and_readonly_input():
    archive = BytesIO()
    with ZipFile(archive, "w") as zipped:
        zipped.writestr("sample.py", "def add(a, b):\n    return a + b\n")
    code = """
import os
import sys
from pathlib import Path

sys.path.insert(0, '/work/source')
from sample import add

def test_controls():
    assert os.geteuid() == 10001
    assert os.statvfs('/input').f_flag & os.ST_RDONLY
    assert os.statvfs('/').f_flag & os.ST_RDONLY
    assert set(Path('/sys/class/net').iterdir()) == {Path('/sys/class/net/lo')}
    assert add(2, 3) == 5
"""
    status, output, coverage = source_runner.execute_source_test(archive.getvalue(), code)
    assert status == 0, output
    assert coverage["status"] == "available"
