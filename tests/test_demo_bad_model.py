"""scripts/demo_bad_model.py: a copy of the champion with its threshold moved, tagged as a
demo that bypassed the gates; and the API refuses to serve it (its check isn't weakened)."""

# ruff: noqa: F811  (tests take the imported `registry` fixture as an argument)

import importlib.util
import json
from pathlib import Path

import mlflow
import pytest

from conftest import ROOT
from log_anomaly.api.model_loader import LoadRefused, load_model
from log_anomaly.api.settings import Settings
from log_anomaly.registry import register as reg
from test_registry import do_register, registry  # noqa: F401  (the fixture)

spec = importlib.util.spec_from_file_location("demo", ROOT / "scripts" / "demo_bad_model.py")
demo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo)


@pytest.fixture
def champion(registry):
    client, log = registry
    assert do_register(client, log())[0] == 0
    client.set_registered_model_alias(reg.MODEL_NAME, "champion", "1")
    return client


def test_the_copy_has_half_the_threshold_and_says_it_is_a_demo(champion, tmp_path):
    client = champion
    version = demo.make_demo(client, out=lambda _: None)
    assert version == "2"
    v1 = client.get_model_version(reg.MODEL_NAME, "1")
    v2 = client.get_model_version(reg.MODEL_NAME, "2")
    assert v2.tags["demo"] == "bad-threshold" and v2.tags["demo_copy_of"] == "v1"
    assert v2.tags["gate_result"] == "bypassed-demo"
    assert not any(k.startswith("gate_") and k != "gate_result" for k in v2.tags)
    assert float(v2.tags["threshold"]) == pytest.approx(float(v1.tags["threshold"]) / 2)
    run = client.get_run(v2.run_id)
    assert run.data.tags["gate_result"] == "bypassed-demo"
    assert run.info.run_id != v1.run_id
    # the served artifact itself has the new threshold
    local = Path(mlflow.artifacts.download_artifacts(f"models:/{reg.MODEL_NAME}/2",
                                                     dst_path=str(tmp_path / "dl")))  # fmt: skip
    (config,) = local.rglob("config.json")
    assert json.loads(config.read_text())["threshold"] == pytest.approx(
        float(v1.tags["threshold"]) / 2
    )
    # no alias moves
    assert str(reg.alias_version(client, "champion").version) == "1"


def test_the_api_refuses_it(champion, tmp_path):
    client = champion
    demo.make_demo(client, out=lambda _: None)
    settings = Settings(model_version="2", model_download_dir=str(tmp_path))
    with pytest.raises(LoadRefused, match="gate_result=bypassed-demo"):
        load_model(settings, client)
