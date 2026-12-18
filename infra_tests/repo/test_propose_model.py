"""scripts/propose_model.sh (offline): it edits only the modelVersion line, and only for a
version that passed the gates (a demo version needs --allow-demo). A fake MLflow answers
the two REST calls; the script runs in a copy of the repo's layout, in a throwaway Git
repository, so the real values files never change."""

import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHART = "deploy/charts/log-anomaly"
GIT_BASH = Path("C:/Program Files/Git/usr/bin/bash.exe")

# version -> (version gate_result, run gate_result, demo tag)
VERSIONS = {
    "2": ("pass", "pass", None),
    "3": ("fail", "fail", None),
    "4": ("bypassed-demo", "bypassed-demo", "bad-threshold"),
    "5": ("pass", "fail", None),  # the version says pass, its run doesn't
    "42": ("pass", "pass", None),  # pinned nowhere, so proposing it changes the line
}


def _bash() -> str | None:
    if os.name == "nt":
        return str(GIT_BASH) if GIT_BASH.exists() else None
    return shutil.which("bash")


def _tags(d: dict) -> list[dict]:
    return [{"key": k, "value": v} for k, v in d.items() if v is not None]


class FakeMlflow(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(url.query))
        body, code = None, 404
        if url.path.endswith("/model-versions/get") and q.get("version") in VERSIONS:
            gate, _, demo = VERSIONS[q["version"]]
            body = {"model_version": {
                "version": q["version"], "status": "READY", "run_id": f"run{q['version']}",
                "tags": _tags({"gate_result": gate, "demo": demo}),
            }}  # fmt: skip
        elif url.path.endswith("/runs/get") and q.get("run_id", "")[3:] in VERSIONS:
            run_gate = VERSIONS[q["run_id"][3:]][1]
            body = {"run": {"data": {"tags": _tags({"gate_result": run_gate})}}}
        if body is not None:
            code = 200
        else:
            body = {"error_code": "RESOURCE_DOES_NOT_EXIST"}
        payload = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def mlflow_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeMlflow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts/propose_model.sh", tmp_path / "scripts")
    (tmp_path / CHART).mkdir(parents=True)
    for env in ("eks", "kind"):
        shutil.copy(ROOT / CHART / f"values-{env}.yaml", tmp_path / CHART)
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    return tmp_path


def run(repo: Path, url: str, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "MLFLOW_TRACKING_URI": url, "PYTHON": Path(sys.executable).as_posix()}
    return subprocess.run(
        [_bash(), "scripts/propose_model.sh", *args],
        cwd=repo, env=env, capture_output=True, text=True, timeout=60,
    )  # fmt: skip


def changed_lines(repo: Path, env: str) -> list[tuple[str, str]]:
    old = (ROOT / CHART / f"values-{env}.yaml").read_text().splitlines()
    new = (repo / CHART / f"values-{env}.yaml").read_text().splitlines()
    assert len(old) == len(new)
    return [(a, b) for a, b in zip(old, new, strict=True) if a != b]


pytestmark = pytest.mark.skipif(not _bash(), reason="needs bash")


@pytest.mark.parametrize("env", ["eks", "kind"])
def test_a_passed_version_changes_only_the_model_version_line(repo, mlflow_url, env):
    r = run(repo, mlflow_url, "42", "--env", env)
    assert r.returncode == 0, r.stderr
    ((old, new),) = changed_lines(repo, env)
    assert old.startswith("  modelVersion:") and new.startswith('  modelVersion: "42"')
    assert old.split("#")[1:] == new.split("#")[1:]  # a trailing comment stays
    assert "git push" in r.stdout and "Nothing is committed or pushed" in r.stdout
    # nothing committed
    log = subprocess.run(["git", "-C", str(repo), "log", "--oneline"],
                         capture_output=True, text=True, check=True).stdout  # fmt: skip
    assert len(log.splitlines()) == 1


@pytest.mark.parametrize(
    "version, why",
    [("3", "didn't pass the gates"), ("5", "run gate_result: fail"), ("9", "doesn't exist")],
)
def test_refused_versions_change_nothing(repo, mlflow_url, version, why):
    r = run(repo, mlflow_url, version)
    assert r.returncode != 0 and why in r.stderr
    assert changed_lines(repo, "eks") == []


def test_a_demo_version_needs_allow_demo(repo, mlflow_url):
    r = run(repo, mlflow_url, "4")
    assert r.returncode != 0 and "demo version" in r.stderr and "--allow-demo" in r.stderr
    assert changed_lines(repo, "eks") == []
    r = run(repo, mlflow_url, "4", "--allow-demo")
    assert r.returncode == 0, r.stderr
    assert "WARNING" in r.stderr and "API will refuse" in r.stderr
    assert len(changed_lines(repo, "eks")) == 1


def test_bad_arguments(repo, mlflow_url):
    for args in ([], ["x"], ["2", "--env", "prod"], ["2", "3"]):
        assert run(repo, mlflow_url, *args).returncode == 2
