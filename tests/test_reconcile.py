"""The champion reconciler (log_anomaly.registry.reconcile): it moves `champion` only
when a rollout is complete, never during a canary or after an abort."""

import json
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from log_anomaly.registry import reconcile as rc
from log_anomaly.registry.reconcile import Served


class FakeRegistry:
    def __init__(self, aliases=None, tags=None):
        self.aliases = dict(aliases or {})
        self.version_tags = {v: dict(t) for v, t in (tags or {}).items()}
        self.writes = []

    def alias(self, alias):
        return self.aliases.get(alias)

    def tags(self, version):
        return self.version_tags.get(version, {})

    def set_tag(self, version, key, value):
        self.writes.append(("tag", version, key, value))
        self.version_tags.setdefault(version, {})[key] = value

    def set_alias(self, alias, version):
        self.writes.append(("alias", alias, version))
        self.aliases[alias] = version

    def delete_alias(self, alias):
        self.writes.append(("delete", alias))
        self.aliases.pop(alias, None)


PASSED = {"1": {"gate_result": "pass"}, "2": {"gate_result": "pass"}}


def test_a_complete_rollout_moves_champion_and_records_the_previous_one():
    reg = FakeRegistry({"champion": "1", "challenger": "2"}, PASSED)
    action, message = rc.reconcile(reg, Served("2"), Served("2"))
    assert action == "set", message
    assert reg.aliases == {"champion": "2"}  # challenger cleared: it was v2
    assert reg.version_tags["2"]["previous_champion"] == "1"


def test_it_is_idempotent():
    reg = FakeRegistry({"champion": "1"}, PASSED)
    rc.reconcile(reg, Served("2"), Served("2"))
    writes = list(reg.writes)
    action, _ = rc.reconcile(reg, Served("2"), Served("2"))
    assert action == "nothing"
    assert reg.writes == writes


def test_during_a_canary_nothing_changes():
    reg = FakeRegistry({"champion": "1"}, PASSED)
    action, message = rc.reconcile(reg, Served("1"), Served("2"))
    assert action == "skipped" and "canary is in progress" in message
    assert reg.writes == []


def test_after_an_abort_nothing_changes():
    # the canary Service points back at the stable pods: both serve the champion
    reg = FakeRegistry({"champion": "1"}, PASSED)
    action, _ = rc.reconcile(reg, Served("1"), Served("1"))
    assert action == "nothing"
    assert reg.writes == []


@pytest.mark.parametrize(
    "stable, canary",
    [(Served(None, "down"), Served("2")), (Served("2"), Served(None, "not ready"))],
)
def test_if_either_side_cannot_be_read_nothing_changes(stable, canary):
    reg = FakeRegistry({"champion": "1"}, PASSED)
    action, _ = rc.reconcile(reg, stable, canary)
    assert action == "skipped"
    assert reg.writes == []


@pytest.mark.parametrize("gate", [None, "fail", "bypassed-demo"])
def test_a_version_that_did_not_pass_the_gates_never_becomes_champion(gate):
    tags = {"1": {"gate_result": "pass"}, "3": {} if gate is None else {"gate_result": gate}}
    reg = FakeRegistry({"champion": "1"}, tags)
    action, message = rc.reconcile(reg, Served("3"), Served("3"))
    assert action == "skipped" and "gate_result" in message
    assert reg.writes == []


def test_a_first_champion_records_none_as_previous():
    reg = FakeRegistry({}, PASSED)
    action, _ = rc.reconcile(reg, Served("1"), Served("1"))
    assert action == "set"
    assert reg.version_tags["1"]["previous_champion"] == "none"


# served(): what /info reports


def _info_server(body):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            payload = json.dumps(body).encode()
            self.send_response(200 if self.path == "/info" else 404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.parametrize(
    "body, version",
    [
        ({"model": {"status": "ready", "loaded": {"version": "4"}}}, "4"),
        ({"model": {"status": "retrying", "reason": "attempt 2 failed"}}, None),
        ({"model": {"status": "ready", "loaded": {}}}, None),
    ],
)
def test_served_reads_the_loaded_version_only_when_ready(body, version):
    server = _info_server(body)
    try:
        got = rc.served(f"http://127.0.0.1:{server.server_port}")
    finally:
        server.shutdown()
    assert got.version == version
    assert (got.problem is None) == (version is not None)


def test_served_when_nothing_answers():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    got = rc.served(f"http://127.0.0.1:{port}", timeout=1)
    assert got.version is None and "unreachable" in got.problem


# Registry: the REST calls, against a real MLflow server


@pytest.fixture(scope="module")
def mlflow_server(tmp_path_factory):
    root = tmp_path_factory.mktemp("mlflow")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    db = (root / "mlflow.db").as_posix()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "mlflow",
            "server",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--backend-store-uri",
            f"sqlite:///{db}",
            "--default-artifact-root",
            (root / "artifacts").as_uri(),
            "--workers",
            "1",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 90
    while True:
        try:
            urllib.request.urlopen(f"{url}/health", timeout=2)
            break
        except OSError:
            if proc.poll() is not None or time.monotonic() > deadline:
                proc.kill()
                pytest.fail("mlflow server did not start")
            time.sleep(0.5)
    yield url
    proc.terminate()
    proc.wait(timeout=20)


def test_the_rest_calls_against_mlflow(mlflow_server):
    from mlflow import MlflowClient

    client = MlflowClient(tracking_uri=mlflow_server, registry_uri=mlflow_server)
    client.create_registered_model(rc.MODEL_NAME)
    for _ in range(2):
        mv = client.create_model_version(rc.MODEL_NAME, source="s3://example-bucket/model")
        client.set_model_version_tag(rc.MODEL_NAME, mv.version, "gate_result", "pass")
    client.set_registered_model_alias(rc.MODEL_NAME, "champion", "1")
    client.set_registered_model_alias(rc.MODEL_NAME, "challenger", "2")

    reg = rc.Registry(mlflow_server)
    assert reg.alias("champion") == "1"
    assert reg.alias("no-such-alias") is None
    assert reg.tags("2") == {"gate_result": "pass"}

    action, message = rc.reconcile(reg, Served("2"), Served("2"))
    assert action == "set", message
    assert client.get_model_version_by_alias(rc.MODEL_NAME, "champion").version == "2"
    assert reg.alias("challenger") is None
    assert client.get_model_version(rc.MODEL_NAME, "2").tags["previous_champion"] == "1"
    assert rc.reconcile(reg, Served("2"), Served("2"))[0] == "nothing"
