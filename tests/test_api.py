"""The inference API against a tiny model in a sqlite MLflow registry (no Docker, no network)."""

# ruff: noqa: F811  (tests take the imported `registry` fixture as an argument)

import json
import logging
import os
import subprocess
import sys
import tomllib
from collections import defaultdict
from pathlib import Path

import mlflow
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from conftest import FIXTURE_LINES, ROOT
from log_anomaly.api import app as api
from log_anomaly.api.model_loader import backoff as api_backoff
from log_anomaly.api.settings import SettingsError, load_settings
from log_anomaly.parsing.lines import block_id
from log_anomaly.registry import register as reg
from test_registry import do_register, registry  # noqa: F401  (the fixture)

NAME = reg.MODEL_NAME
UNKNOWN_LINE = "081109 203615 148 INFO dfs.NeverSeenBefore: a message no template matches"


def fixture_groups(n: int = 8) -> list[dict]:
    """The first n blocks of the fixture log, as API groups."""
    by_block = defaultdict(list)
    for raw in FIXTURE_LINES:
        line = raw.decode().rstrip("\r\n")
        blk = block_id(line)
        if blk:
            by_block[blk].append(line)
    return [{"id": b, "lines": lines} for b, lines in list(by_block.items())[:n]]


def make_app(version="1", **settings):
    s = load_settings(model_version=version, load_attempts=1, **settings)
    app = api.create_app(s, client=mlflow.MlflowClient(), start_loading=False)
    return app, app.state.loader


@pytest.fixture
def served(registry):
    """v1 registered through the gates, loaded: (client, app, loader)."""
    client, log = registry
    run_id = log()
    assert do_register(client, run_id)[0] == 0
    app, loader = make_app("1")
    loader.run()  # what the background thread does, synchronously
    assert loader.ready, loader.reason
    with TestClient(app) as http:
        yield http, app, run_id


# settings and readiness


def test_model_version_is_required(monkeypatch):
    monkeypatch.delenv("MODEL_VERSION", raising=False)
    with pytest.raises(SettingsError, match="MODEL_VERSION is required"):
        load_settings()
    for alias in ("champion", "latest", "0"):
        with pytest.raises(SettingsError, match="aliases and 'latest' are not served"):
            load_settings(model_version=alias)


def test_the_process_refuses_to_start_without_a_version():
    env = {k: v for k, v in os.environ.items() if k != "MODEL_VERSION"}
    proc = subprocess.run(
        [sys.executable, "-m", "log_anomaly.api"], env=env, capture_output=True, text=True,
        timeout=60,
    )  # fmt: skip
    assert proc.returncode == 2
    assert "MODEL_VERSION is required" in proc.stderr


def test_not_ready_until_loaded_then_ready(served):
    app, loader = make_app("1")
    with TestClient(app) as http:
        r = http.get("/health/ready")
        assert r.status_code == 503 and r.json()["status"] == "loading"
        assert http.post("/detect", json={"source": "hdfs_replay", "groups": fixture_groups(1)}
                         ).status_code == 503  # fmt: skip
        assert "log_anomaly_ready 0.0" in http.get("/metrics").text
        loader.run()
        r = http.get("/health/ready")
        assert r.status_code == 200 and r.json()["status"] == "ready"
        assert "log_anomaly_ready 1.0" in http.get("/metrics").text


def test_a_version_that_does_not_exist_stays_not_ready(served):
    app, loader = make_app("999")
    loader.run()
    with TestClient(app) as http:
        r = http.get("/health/ready")
        assert r.status_code == 503 and r.json()["status"] == "failed"
        assert "999" in r.json()["reason"]
        assert http.get("/health/live").status_code == 200  # the process stays up


def test_a_version_registered_later_is_loaded_by_the_retries(registry):
    """A new account: the pin (v1) is merged before training registers v1. The pod
    retries with backoff, stays not ready meanwhile, and loads v1 once it exists."""
    client, log = registry
    s = load_settings(model_version="1", load_retry_seconds=5, load_retry_max_seconds=20)
    waits, states = [], []

    def sleep(seconds):  # stands in for the wait between tries
        waits.append(seconds)
        states.append((loader.status, loader.ready))
        if len(waits) == 4:  # meanwhile, training registers v1 through the gates
            assert do_register(client, log())[0] == 0

    loader = api.ModelLoader(s, client=mlflow.MlflowClient(), sleep=sleep)
    loader.run()
    assert waits == [5, 10, 20, 20]  # doubling, at most load_retry_max_seconds
    assert all(st == ("retrying", False) for st in states)  # never ready meanwhile
    assert loader.ready and loader.attempts == 5 and loader.model.version == "1"


def test_while_retrying_the_api_is_not_ready_and_says_why(served):
    app, loader = make_app("999")
    loader.settings = load_settings(model_version="999", load_retry_seconds=5)
    loader._sleep = lambda _s: loader.stop()  # one failure, then stop (shutdown)
    loader.run()
    with TestClient(app) as http:
        r = http.get("/health/ready")
        body = r.json()
        assert r.status_code == 503 and body["status"] == "retrying"
        assert body["reason"].startswith("attempt 1 failed, next in 5 s:")
        assert "999" in body["reason"]


def test_backoff_doubles_up_to_the_most():
    assert [api_backoff(n, 5, 120) for n in range(1, 8)] == [5, 10, 20, 40, 80, 120, 120]
    assert api_backoff(10_000, 5, 120) == 120


def test_a_version_whose_run_did_not_pass_the_gates_stays_not_ready(registry):
    client, log = registry
    run_id = log()  # never gated: no gate_result tag
    model_id = reg.logged_model_id(client, client.get_run(run_id))
    mlflow.register_model(f"models:/{model_id}", NAME)
    app, loader = make_app("1")
    loader.run()
    assert loader.status == "failed"
    assert "gate_result=missing" in loader.reason and "only versions" in loader.reason
    with TestClient(app) as http:
        assert http.get("/health/ready").status_code == 503


def test_a_transient_failure_is_retried(served):
    s = load_settings(model_version="1", load_attempts=3, load_retry_seconds=0)
    real, calls = mlflow.MlflowClient(), []

    class Flaky:
        def __getattr__(self, name):
            return getattr(real, name)

        def get_model_version(self, *args):
            calls.append(1)
            if len(calls) < 2:
                raise ConnectionError("registry unreachable")
            return real.get_model_version(*args)

    loader = api.ModelLoader(s, client=Flaky(), sleep=lambda _s: None)
    loader.run()
    assert loader.ready and len(calls) == 2


# /detect


def test_detect_response(served):
    http, app, run_id = served
    groups = fixture_groups(3)
    r = http.post("/detect", json={"source": "hdfs_replay", "groups": groups})
    assert r.status_code == 200
    assert r.headers["X-Model-Version"] == "1"
    body = r.json()
    assert body["model_name"] == NAME and body["model_version"] == "1"
    assert len(body["request_id"]) == 32 and r.headers["X-Request-ID"] == body["request_id"]
    assert [g["id"] for g in body["groups"]] == [g["id"] for g in groups]
    for g, sent in zip(body["groups"], groups, strict=True):
        assert set(g) == {"id", "score", "is_anomaly", "unknown_lines", "n_lines"}
        assert g["n_lines"] == len(sent["lines"]) and g["unknown_lines"] == 0
        assert g["is_anomaly"] == (g["score"] > app.state.loader.model.threshold)


def test_an_unknown_line_is_counted(served):
    http, _, _ = served
    group = fixture_groups(1)[0]
    group["lines"].append(UNKNOWN_LINE)
    r = http.post("/detect", json={"source": "k8s_live", "groups": [group]})
    assert r.status_code == 200 and r.json()["groups"][0]["unknown_lines"] == 1


@pytest.mark.parametrize(
    "body",
    [
        {"source": "somewhere", "groups": [{"id": "a", "lines": ["x"]}]},
        {"groups": [{"id": "a", "lines": ["x"]}]},
        {"source": "hdfs_replay", "groups": []},
        {"source": "hdfs_replay", "groups": [{"id": "a", "lines": []}]},
        {"source": "hdfs_replay", "groups": [{"id": "", "lines": ["x"]}]},
        {"source": "hdfs_replay", "groups": [{"id": "a", "lines": ["x"]}], "extra": 1},
    ],
)
def test_invalid_requests_are_422(served, body):
    http, _, _ = served
    assert http.post("/detect", json=body).status_code == 422


def test_the_limits(served):
    http, app, _ = served
    s = app.state.settings
    one = {"id": "a", "lines": ["x"]}

    def post(groups, **kw):
        return http.post("/detect", json={"source": "hdfs_replay", "groups": groups}, **kw)

    too_many = [{"id": f"g{i}", "lines": ["x"]} for i in range(s.max_groups + 1)]
    r = post(too_many)
    assert r.status_code == 413 and f"at most {s.max_groups}" in r.json()["detail"]
    r = post([{"id": "a", "lines": ["x"] * (s.max_lines + 1)}])
    assert r.status_code == 413 and "per request" in r.json()["detail"]
    r = post([{"id": "a", "lines": ["x" * (s.max_line_length + 1)]}])
    assert r.status_code == 422 and "longer than" in r.json()["detail"]
    r = post([{"id": "a" * (s.max_group_id_length + 1), "lines": ["x"]}])
    assert r.status_code == 422
    r = post([one, one])
    assert r.status_code == 422 and "more than once" in r.json()["detail"]


def test_the_body_size_cap(registry):
    client, log = registry
    do_register(client, log())
    app, loader = make_app("1", max_body_bytes=1000)
    loader.run()
    with TestClient(app) as http:
        big = {"source": "hdfs_replay", "groups": [{"id": "a", "lines": ["x" * 2000]}]}
        r = http.post("/detect", json=big)
        assert r.status_code == 413 and "larger than 1000 bytes" in r.json()["detail"]
        # without a Content-Length header (chunked), too
        chunks = (json.dumps(big)[i : i + 100].encode() for i in range(0, 2100, 100))
        r = http.post("/detect", content=chunks, headers={"content-type": "application/json"})
        assert r.status_code == 413


# parity, metrics, the prediction log, /info


def test_api_scores_equal_the_pyfunc(served):
    http, _, _ = served
    groups = fixture_groups(10)
    r = http.post("/detect", json={"source": "hdfs_replay", "groups": groups})
    model = mlflow.pyfunc.load_model(f"models:/{NAME}/1")
    frame = pd.DataFrame(
        {
            "line": [line for g in groups for line in g["lines"]],
            "block_id": [g["id"] for g in groups for _ in g["lines"]],
        }
    )
    expected = model.predict(frame).set_index("block_id")
    for g in r.json()["groups"]:
        row = expected.loc[g["id"]]
        assert g["score"] == row["score"] and g["is_anomaly"] == bool(row["is_anomaly"])
        assert g["unknown_lines"] == row["unknown_lines"] and g["n_lines"] == row["n_lines"]


def test_every_sources_counters_start_at_zero_once_ready(served):
    # a series first scraped at its value N reads as rate 0: k8s_live's first
    # traffic would be invisible to rate() if its counters only appeared then
    http, _, _ = served
    text = http.get("/metrics").text
    for source in ("hdfs_replay", "k8s_live"):
        labels = f'model_version="1",source="{source}"'
        assert f"log_anomaly_lines_total{{{labels}}} " in text
        assert f"log_anomaly_unknown_lines_total{{{labels}}} " in text
        for outcome in ("anomaly", "normal"):
            assert (
                f'log_anomaly_predictions_total{{model_version="1",outcome="{outcome}",'
                f'source="{source}"}} '
            ) in text
        assert f'log_anomaly_capture_records_total{{source="{source}"}} ' in text


def test_metrics_labels_and_no_group_ids(served):
    http, _, run_id = served
    groups = fixture_groups(4)
    groups[0]["lines"].append(UNKNOWN_LINE)
    http.post("/detect", json={"source": "hdfs_replay", "groups": groups})
    http.post("/detect", json={"source": "k8s_live", "groups": groups[:1]})
    text = http.get("/metrics").text
    model = http.get("/info").json()["model"]["loaded"]
    assert (
        f'log_anomaly_model_info{{name="{NAME}",parser_version="{model["parser_version"]}",'
        f'run_id="{run_id}",version="1"}} 1.0'
    ) in text
    n_normal = sum(
        1 for line in text.splitlines()
        if line.startswith("log_anomaly_predictions_total{")
        and 'model_version="1"' in line and 'source="hdfs_replay"' in line
    )  # fmt: skip
    assert n_normal >= 1
    assert 'log_anomaly_unknown_lines_total{model_version="1",source="hdfs_replay"} 1.0' in text
    assert 'log_anomaly_unknown_lines_total{model_version="1",source="k8s_live"} 1.0' in text
    assert 'log_anomaly_score_bucket{le="0.5",model_version="1",source="hdfs_replay"}' in text
    assert 'route="/detect"' in text and "log_anomaly_model_load_seconds{" in text
    for g in groups:
        assert g["id"] not in text


def test_the_prediction_log(served):
    http, _, _ = served
    records = []

    class Keep(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Keep()
    api.predictions_log.addHandler(handler)
    try:
        groups = fixture_groups(2)
        r = http.post("/detect", json={"source": "hdfs_replay", "groups": groups})
    finally:
        api.predictions_log.removeHandler(handler)
    assert len(records) == 2
    for text, g in zip(records, groups, strict=True):
        entry = json.loads(text)
        assert set(entry) == {
            "ts", "event", "request_id", "id", "score", "is_anomaly", "unknown_lines",
            "model_version", "source",
        }  # fmt: skip
        assert entry["id"] == g["id"] and entry["model_version"] == "1"
        assert entry["request_id"] == r.json()["request_id"]
        assert not any(line in text for line in g["lines"])  # never the raw lines


def test_info(served):
    http, _, run_id = served
    body = http.get("/info").json()
    assert body["app"] == {"name": "log-anomaly-api", "version": "0.1.0", "git_sha": "unknown"}
    loaded = body["model"]["loaded"]
    assert body["model"]["assigned"] == {"name": NAME, "version": "1"}
    assert body["model"]["status"] == "ready"
    assert loaded["version"] == "1" and loaded["run_id"] == run_id
    assert loaded["parser_version"] and loaded["threshold"] > 0
    assert loaded["loaded_at"].endswith("+00:00") and loaded["load_seconds"] > 0


def test_scoring_code_must_match_the_image(served, tmp_path):
    from log_anomaly.api.model_loader import LoadRefused, check_scoring_code

    local = Path(mlflow.artifacts.download_artifacts(f"models:/{NAME}/1", dst_path=str(tmp_path)))
    check_scoring_code(local)  # the model logged from this code: identical
    target = local / "code" / "log_anomaly" / "parsing" / "lines.py"
    target.write_text(target.read_text() + "\n# changed\n")
    with pytest.raises(LoadRefused, match="parsing/lines.py"):
        check_scoring_code(local)


# the serve extra stays slim


def test_the_serve_extra_excludes_training_packages():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    serving = [*project["dependencies"], *project["optional-dependencies"]["serve"]]
    names = {d.split("==")[0].split("[")[0].split(">")[0].strip().lower() for d in serving}
    assert not names & {"mlflow", "dvc", "drain3", "apache-airflow", "matplotlib", "pyarrow"}
    assert "mlflow-skinny" in names


def test_a_model_logged_on_windows_loads_on_linux(tmp_path):
    from log_anomaly.api.model_loader import normalise_model_code_path

    windows = (
        r"C:\Users\someone\AppData\Local\Temp\tmp1\model_files\code\log_anomaly\pyfunc_model.py"
    )
    conf = {"flavors": {"python_function": {"model_code_path": windows, "code": "code"}},
            "run_id": "abc"}  # fmt: skip
    (tmp_path / "MLmodel").write_text(json.dumps(conf), encoding="utf-8")  # JSON is YAML
    assert normalise_model_code_path(tmp_path) == windows
    import yaml

    fixed = yaml.safe_load((tmp_path / "MLmodel").read_text(encoding="utf-8"))
    assert fixed["flavors"]["python_function"]["model_code_path"] == "pyfunc_model.py"
    assert fixed["run_id"] == "abc"
    assert normalise_model_code_path(tmp_path) is None  # already fine: unchanged

    linux = {"flavors": {"python_function": {"model_code_path": "/tmp/x/pyfunc_model.py"}}}
    (tmp_path / "MLmodel").write_text(json.dumps(linux), encoding="utf-8")
    assert normalise_model_code_path(tmp_path) is None


def test_a_logged_model_records_its_code_by_name(served, tmp_path):
    local = Path(mlflow.artifacts.download_artifacts(f"models:/{NAME}/1", dst_path=str(tmp_path)))
    import yaml

    conf = yaml.safe_load((local / "MLmodel").read_text(encoding="utf-8"))
    assert conf["flavors"]["python_function"]["model_code_path"] == "pyfunc_model.py"
    assert not (local / "code" / "log_anomaly" / "api").exists()  # only the scoring code
