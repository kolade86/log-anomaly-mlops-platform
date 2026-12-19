"""The pipeline's orchestration logic, without Airflow (runs in CI)."""

import json
import subprocess
import sys
from functools import partial
from pathlib import Path

import pytest
import yaml

from conftest import ROOT
from log_anomaly.orchestration import pipeline
from log_anomaly.orchestration.pipeline import (
    Outcome,
    PipelineError,
    Settings,
    Workspace,
    capture_run_id,
    outcome_from_register,
    pipeline_key,
    stage_data_deps,
    stage_status,
    summary_line,
)
from log_anomaly.training import train as train_module
from log_anomaly.training.train import changed_paths

SHA = "0123456789abcdef0123456789abcdef01234567"
RUN_ID = "39502fd664644321a240dd526112e8d6"


def settings(tmp_path, repo_url="unused") -> Settings:
    return Settings(
        repo_url=repo_url,
        workspace_root=tmp_path / "workspaces",
        venv_bin=Path(sys.executable).parent,  # this venv has dvc (requirements-dev.txt)
        mlflow_uri="http://mlflow.invalid:5000",
        s3_endpoint="http://objectstore:8333",
        s3_access_key="key",
        s3_secret_key="secret",
    )


# the idempotency key


def test_the_key_is_stable_and_changes_with_each_input():
    key = pipeline_key(SHA, b"raw", b"params", False)
    assert key == pipeline_key(SHA, b"raw", b"params", False)
    assert len(key) == 16 and int(key, 16) >= 0
    others = {
        pipeline_key("f" * 40, b"raw", b"params", False),
        pipeline_key(SHA, b"raw2", b"params", False),
        pipeline_key(SHA, b"raw", b"params2", False),
        pipeline_key(SHA, b"raw", b"params", True),
    }
    assert key not in others and len(others) == 4


def test_data_version_is_the_raw_data_hash():
    raw = (ROOT / "data" / "raw.dvc").read_bytes()
    md5 = yaml.safe_load(raw)["outs"][0]["md5"]
    assert pipeline.data_version(raw) == md5[:8]


def test_the_published_ct_slice_changes_the_key_and_the_data_version():
    raw, ct = (ROOT / "data" / "raw.dvc").read_bytes(), (ROOT / "data" / "ct.dvc").read_bytes()
    ct_md5 = yaml.safe_load(ct)["outs"][0]["md5"]
    assert pipeline.data_version(raw, ct) == pipeline.data_version(raw) + "+" + ct_md5[:8]
    published = ct.replace(ct_md5.encode(), b"f" * 32 + b".dir")
    keys = {
        pipeline_key(SHA, raw, b"p", False),  # a commit without data/ct.dvc: as before
        pipeline_key(SHA, raw, b"p", False, ct_dvc=ct),
        pipeline_key(SHA, raw, b"p", False, ct_dvc=published),
    }
    assert len(keys) == 3


# which data each stage pulls (from the real dvc.yaml)


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        ("split", ["data/raw"]),
        ("parse", ["data/splits/train.log"]),
        (
            "features",
            [
                "artifacts/parser",
                "data/splits/train.log",
                "data/splits/heldout.log",
                "data/ct",
                "data/splits/blocks.csv",
                "data/splits/summary.json",
            ],
        ),
        (
            "train",
            [
                "data/features/train.parquet",
                "data/features/heldout.parquet",
                "data/features/ct.parquet",
                "data/splits/blocks.csv",
                "artifacts/parser",
            ],
        ),
    ],
)
def test_stage_data_deps_skip_code(stage, expected):
    dvc_yaml = yaml.safe_load((ROOT / "dvc.yaml").read_text())
    assert stage_data_deps(dvc_yaml, stage, {"data/raw.dvc", "data/ct.dvc"}) == expected


# reading DVC's and training's output


def test_stage_status():
    assert stage_status("Running stage 'train':\n> python -m ...", "train") == "ran"
    assert stage_status("Stage 'parse' didn't change, skipping", "parse") == "skipped"
    assert stage_status("Stage 'split' is cached - skipping run", "split") == "cached"
    with pytest.raises(PipelineError, match="can't tell"):
        stage_status("Stage 'parse' didn't change, skipping", "train")


def test_the_run_id_is_captured_from_the_train_output():
    output = f"Running stage 'train':\nMLflow run {RUN_ID} in experiment log-anomaly\n"
    assert capture_run_id(output) == RUN_ID
    assert capture_run_id(output + output) == RUN_ID  # printed twice: still one run
    with pytest.raises(PipelineError, match="found 0"):
        capture_run_id("MLFLOW_TRACKING_URI is not set: skipped MLflow logging")
    with pytest.raises(PipelineError, match="found 2"):
        capture_run_id(output + output.replace(RUN_ID, "f" * 32))


# outcomes: registered, rejected and already registered are successes


def test_outcomes_that_end_the_task_successfully():
    reg = outcome_from_register(0, {"outcome": "registered", "version": "3", "run_id": RUN_ID})
    assert reg == Outcome("registered", "registered v3 (challenger)", RUN_ID, "3")
    again = outcome_from_register(0, {"outcome": "already registered", "version": "3"})
    assert again.message == "already registered as v3"
    rejected = outcome_from_register(
        1, {"outcome": "rejected", "reasons": ["quality: F1 short by 0.1", "lineage: missing x"]}
    )
    assert rejected.outcome == "rejected"
    assert rejected.message == "rejected (quality: F1 short by 0.1; lineage: missing x)"


@pytest.mark.parametrize(
    ("code", "record"),
    [
        (2, {"outcome": "error", "error": "run abc not found"}),
        (1, None),  # crashed before writing the outcome
        (0, {"outcome": "rejected"}),  # inconsistent
        (137, {}),  # killed
    ],
)
def test_errors_fail_the_task(code, record):
    with pytest.raises(PipelineError, match="registration failed"):
        outcome_from_register(code, record)


def test_register_without_a_new_training_run_is_up_to_date(tmp_path):
    out = pipeline.register(settings(tmp_path), SHA, {"status": "skipped"}, "k", "r", "main")
    assert out["outcome"] == "up to date" and "train stage was up to date" in out["message"]


def test_summary_lines():
    resolved = {"git_sha": SHA, "git_ref": "main", "data_version": "abcd1234", "key": "k1"}
    stages = [
        {"stage": "split", "status": "skipped"},
        {"stage": "parse", "status": "skipped"},
        {"stage": "features", "status": "skipped"},
        {"stage": "train", "status": "ran"},
    ]
    line = summary_line(resolved, stages, {"message": "registered v3 (challenger)"}, None)
    assert line == (
        "commit 0123456 (main), data abcd1234, key k1: ran train; "
        "skipped split, parse, features: registered v3 (challenger)"
    )
    done = summary_line(resolved, [None] * 4, None, {"outcome": "registered", "run_id": RUN_ID})
    assert done.endswith("already processed: registered (run 39502fd6)")


def test_retry_call_backs_off_then_gives_up():
    calls, sleeps = [], []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise PipelineError("connection refused")
        return "ok"

    assert pipeline.retry_call(flaky, attempts=3, delay=1, sleep=sleeps.append) == "ok"
    assert sleeps == [1, 2]  # exponential

    def down():
        raise PipelineError("down")

    with pytest.raises(PipelineError):
        pipeline.retry_call(down, 2, 1, sleeps.append)
    with pytest.raises(ValueError):  # not transient: no retry
        pipeline.retry_call(lambda: int("x"), 3, 1, sleeps.append)


# the environment passed to pipeline commands


def test_pipeline_commands_get_no_airflow_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRFLOW__DATABASE__SQL_ALCHEMY_CONN", "postgresql://secret")
    monkeypatch.setenv("AIRFLOW_CONN_OBJECTSTORE", "{...}")
    monkeypatch.setenv("PYTHONPATH", "/somewhere")
    s = settings(tmp_path)
    env = s.env()
    assert not [k for k in env if k.startswith("AIRFLOW")]
    assert "PYTHONPATH" not in env  # the image's installed package (orchestration helpers)
    assert env["PATH"].startswith(str(s.venv_bin))
    assert env["AWS_ACCESS_KEY_ID"] == "key" and env["MLFLOW_TRACKING_URI"] == s.mlflow_uri
    assert s.env(Path("/ws/src"))["PYTHONPATH"] == str(Path("/ws/src"))  # the commit's code


# the dvc.lock hand-off, and the workspace against a real (local) Git repository


def test_the_lock_hand_off_round_trips(tmp_path):
    ws = Workspace(tmp_path, settings(tmp_path))
    (tmp_path / "dvc.lock").write_text("committed\n")
    ws.write_lock(None)  # the first task: keep the committed lock
    assert ws.lock() == "committed\n"
    lock = (ROOT / "dvc.lock").read_text(encoding="utf-8")
    ws.write_lock(lock)
    assert ws.lock() == lock and b"\r\n" not in (tmp_path / "dvc.lock").read_bytes()


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    """A tiny committed repository with the files resolve_ref reads."""
    repo = tmp_path / "origin"
    (repo / ".dvc").mkdir(parents=True)
    (repo / ".dvc" / "config").write_text(
        "[core]\n    remote = objectstore\n['remote \"objectstore\"']\n    url = s3://dvc\n"
    )
    (repo / "data").mkdir()
    (repo / "data" / "raw.dvc").write_text("outs:\n- md5: 0123456789abcdef.dir\n  path: raw\n")
    (repo / "params.yaml").write_text("train:\n  n_estimators: 200\n")
    (repo / "dvc.lock").write_text("schema: '2.0'\nstages: {}\n")
    (repo / ".gitignore").write_text("/.dvc/config.local\n")
    _git("init", "-q", cwd=repo)
    _git("add", ".", cwd=repo)
    _git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "c", cwd=repo)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True)
    return repo, sha.stdout.strip()


def test_resolve_ref_pins_a_commit_and_leaves_no_workspace(tmp_path, repo):
    origin, sha = repo
    s = settings(tmp_path, origin.as_uri())
    branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=origin, capture_output=True, text=True
    ).stdout.strip()
    resolved = pipeline.resolve_ref(s, branch, force_train=True)
    assert resolved["git_sha"] == sha
    assert resolved["key"] == pipeline_key(
        sha, (origin / "data/raw.dvc").read_bytes(), (origin / "params.yaml").read_bytes(), True
    )
    assert resolved["data_version"] == "01234567"
    assert resolved["lock"] == (origin / "dvc.lock").read_text()
    assert list(s.workspace_root.iterdir()) == []  # deleted after the task


def test_resolve_ref_reads_the_published_ct_slice(tmp_path, repo):
    origin, _ = repo
    (origin / "data" / "ct.dvc").write_text("outs:\n- md5: 89abcdef01234567.dir\n  path: ct\n")
    _git("add", ".", cwd=origin)
    _git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "ct",
         cwd=origin)  # fmt: skip
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=origin, capture_output=True, text=True)
    s = settings(tmp_path, origin.as_uri())
    resolved = pipeline.resolve_ref(s, sha.stdout.strip(), force_train=False)
    assert resolved["data_version"] == "01234567+89abcdef"
    raw, params = (origin / "data/raw.dvc").read_bytes(), (origin / "params.yaml").read_bytes()
    ct = (origin / "data/ct.dvc").read_bytes()
    assert resolved["key"] == pipeline_key(sha.stdout.strip(), raw, params, False, ct_dvc=ct)


def test_the_workspace_is_deleted_when_a_step_fails(tmp_path, repo):
    origin, sha = repo
    s = settings(tmp_path, origin.as_uri())
    with pytest.raises(RuntimeError, match="boom"), pipeline.workspace(s, sha, "split") as ws:
        assert ws.sha == sha
        config = (ws.root / ".dvc" / "config.local").read_text()
        assert "http://objectstore:8333" in config and "secret" not in config  # no credentials
        (ws.root / "big.bin").write_bytes(b"0" * 1024)
        raise RuntimeError("boom")
    assert list(s.workspace_root.iterdir()) == []


def test_a_clone_failure_is_reported_once_for_airflow_to_retry(tmp_path, monkeypatch):
    fetches = []
    real_run = Workspace.run

    def counting_run(self, cmd, code=False, check=True):
        if cmd[:2] == ["git", "fetch"]:
            fetches.append(1)
        return real_run(self, cmd, code, check)

    monkeypatch.setattr(Workspace, "run", counting_run)
    monkeypatch.setattr(pipeline.time, "sleep", lambda _: None)
    s = settings(tmp_path, (tmp_path / "missing").as_uri())
    with pytest.raises(PipelineError, match="git fetch failed"):
        pipeline.resolve_ref(s, "main", False)
    assert len(fetches) == 1  # one retry layer: Airflow's
    assert list(s.workspace_root.iterdir()) == []
    with pytest.raises(PipelineError), pipeline.workspace(s, "main", "register", attempts=3):
        pass
    assert len(fetches) == 4  # the register task (never retried by Airflow) retries in process


# git status -> changed paths (for the reproducibility gate)


def test_changed_paths_keeps_the_first_letter_of_a_leading_space_line():
    # git status --porcelain's first line is " M dvc.lock": stripping the whole
    # output first gave "M dvc.lock" and the slice gave "vc.lock" (problem 43)
    assert changed_paths(" M dvc.lock\n") == ["dvc.lock"]
    assert changed_paths(" M dvc.lock\n M src/a.py\n") == ["dvc.lock", "src/a.py"]


def test_lineage_reads_the_full_file_name_from_a_real_repo(tmp_path, monkeypatch):
    """End to end through _git: a modified, committed dvc.lock in a real repo."""
    run = partial(subprocess.run, cwd=tmp_path, check=True, capture_output=True)
    run(["git", "init", "-q"])
    run(["git", "config", "user.email", "t@example.invalid"])
    run(["git", "config", "user.name", "t"])
    (tmp_path / "dvc.lock").write_text("a\n")
    run(["git", "add", "dvc.lock"])
    run(["git", "commit", "-qm", "lock"])
    (tmp_path / "dvc.lock").write_text("b\n")
    monkeypatch.chdir(tmp_path)
    status = train_module._git("status", "--porcelain", strip=False)
    assert changed_paths(status) == ["dvc.lock"]


def test_changed_paths_from_porcelain():
    porcelain = ' M dvc.lock\n?? notes.txt\nR  old.py -> src/new.py\n M "a b.py"\n'
    assert changed_paths(porcelain) == ["dvc.lock", "notes.txt", "src/new.py", "a b.py"]
    many = "".join(f" M f{i}.py\n" for i in range(30))
    paths = changed_paths(many)
    assert len(paths) == 20 and paths[-1] == "... and 11 more"


# run or skip: decided from `dvc status` and dvc.lock, without the data


def lock_with(train_features_md5="a" * 32, features_out_md5="a" * 32, raw_in_split="r" * 32):
    return {
        "stages": {
            "split": {
                "deps": [{"path": "data/raw", "md5": raw_in_split + ".dir"}],
                "outs": [{"path": "data/splits/train.log", "md5": "s" * 32}],
            },
            "features": {
                "deps": [{"path": "data/splits/train.log", "md5": "s" * 32}],
                "outs": [{"path": "data/features/train.parquet", "md5": features_out_md5}],
            },
            "train": {
                "deps": [
                    {"path": "data/features/train.parquet", "md5": train_features_md5},
                    {"path": "src/log_anomaly/training", "md5": "c" * 32 + ".dir"},
                ],
                "outs": [{"path": "artifacts/model", "md5": "m" * 32 + ".dir"}],
            },
        }
    }


RAW_DVC = {"data/raw.dvc": {"outs": [{"path": "raw", "md5": "r" * 32 + ".dir"}]}}
MISSING_DATA = {
    "train": [
        {"changed deps": {r"data\features\train.parquet": "deleted"}},
        {"changed outs": {r"artifacts\model": "not in cache"}},
    ]
}


# `dvc status <stage> --cloud --json` in a fresh clone (formats seen with DVC 3.67):
# in the remote -> "deleted"; a file the remote lacks -> "missing"; a directory
# whose .dir listing the remote lacks -> not listed at all
IN_REMOTE = {r"artifacts\model\MLmodel": "deleted", "artifacts/model/python_env.yaml": "deleted"}


def test_outputs_in_the_remote_are_not_missing():
    assert pipeline.missing_from_remote("train", IN_REMOTE, lock_with()) == []
    split = {"data/splits/train.log": "deleted"}
    assert pipeline.missing_from_remote("split", split, lock_with()) == []


@pytest.mark.parametrize(
    "cloud",
    [
        {},  # a new account: the directory's .dir isn't in the remote
        {"artifacts/model/MLmodel": "missing"},
        {"artifacts/model/MLmodel": "deleted", "artifacts/model/x.pkl": "missing"},
        {"artifacts/model/MLmodel": "new"},  # in a local cache only
        {"artifacts/model_old/MLmodel": "deleted"},  # another path with the same prefix
    ],
)
def test_outputs_not_confirmed_in_the_remote_are_missing(cloud):
    assert pipeline.missing_from_remote("train", cloud, lock_with()) == [
        "artifacts/model is not in the DVC remote"
    ]


def test_a_missing_file_output_is_named():
    reasons = pipeline.missing_from_remote(
        "split", {"data/splits/train.log": "missing"}, lock_with()
    )
    assert reasons == ["data/splits/train.log is not in the DVC remote"]


class _Clone:
    """A clone whose `dvc status` says up to date and `--cloud` says `cloud`."""

    def __init__(self, root, cloud):
        self.root, self.cloud, self.calls = root, cloud, []

    def dvc(self, *args, **kwargs):
        self.calls.append(args)
        if "--cloud" in args:
            if isinstance(self.cloud, Exception):
                raise self.cloud
            return "WARNING: Some of the cache files do not exist\n" + json.dumps(self.cloud)
        return json.dumps(MISSING_DATA)

    def lock(self):
        return yaml.safe_dump(lock_with())


def test_a_new_account_runs_every_stage_without_force_all(tmp_path):
    """Stage 9, run 1: dvc.lock said up to date, the bucket was empty, all skipped."""
    for stage in ("split", "features", "train"):
        clone = _Clone(tmp_path, {})
        assert pipeline.decide(clone, stage) == [
            f"{out} is not in the DVC remote" for out in pipeline._hashes(
                lock_with()["stages"][stage]["outs"]
            )
        ]  # fmt: skip
        assert any("--cloud" in c for c in clone.calls)


def test_up_to_date_and_in_the_remote_is_skipped(tmp_path):
    assert pipeline.decide(_Clone(tmp_path, IN_REMOTE), "train") == []


def test_the_remote_is_not_asked_when_the_stage_must_run_anyway(tmp_path):
    clone = _Clone(tmp_path, {})
    clone.lock = lambda: yaml.safe_dump(lock_with(train_features_md5="b" * 32))
    assert pipeline.decide(clone, "train")
    assert not any("--cloud" in c for c in clone.calls)


def test_a_failed_remote_check_is_retried_not_permanent(tmp_path):
    clone = _Clone(tmp_path, PipelineError("dvc status failed (exit 255): S3 timeout"))
    with pytest.raises(PipelineError) as err:
        pipeline.decide(clone, "train")
    assert not isinstance(err.value, pipeline.PermanentError)


# seen live in a new account (stage 12): the JSON line, then DVC's warning about a
# directory output that is in neither the local cache nor the remote
CLOUD_THEN_WARNING = (
    "{}\n"
    "WARNING: Some of the cache files do not exist neither locally nor on remote. "
    "Missing cache files:\n"
    "name: artifacts/model, md5: " + "m" * 32 + ".dir\n"
)


def test_a_warning_after_the_json_is_ignored_and_the_missing_output_runs_the_stage(tmp_path):
    clone = _Clone(tmp_path, {})
    clone.dvc = lambda *a, **k: CLOUD_THEN_WARNING if "--cloud" in a else json.dumps(MISSING_DATA)
    assert pipeline.decide(clone, "train") == ["artifacts/model is not in the DVC remote"]


def test_a_warning_after_the_local_status_is_ignored(tmp_path):
    clone = _Clone(tmp_path, IN_REMOTE)
    local = json.dumps(MISSING_DATA) + "\nWARNING: Some of the cache files do not exist\n"
    clone.dvc = lambda *a, **k: json.dumps(IN_REMOTE) if "--cloud" in a else local
    assert pipeline.decide(clone, "train") == []


@pytest.mark.parametrize(
    "output",
    [
        '{"a": "deleted"}',
        'WARNING: before\n{"a": "deleted"}',
        '{"a": "deleted"}\nWARNING: after\nmd5: x.dir',
        '{"a": "new"}\n{"a": "deleted"}',  # the last object wins
    ],
)
def test_json_object_finds_the_last_json_line(output):
    assert pipeline.json_object(output) == {"a": "deleted"}


@pytest.mark.parametrize("output", ["", "not json", "WARNING: x\n[1, 2]", "{broken"])
def test_json_object_without_one_is_a_value_error(output):
    with pytest.raises(ValueError, match="no JSON object"):
        pipeline.json_object(output)


def test_a_garbled_remote_answer_is_permanent(tmp_path):
    clone = _Clone(tmp_path, {})
    clone.dvc = lambda *a, **k: "not json" if "--cloud" in a else json.dumps(MISSING_DATA)
    with pytest.raises(pipeline.PermanentError, match="dvc status --cloud"):
        pipeline.decide(clone, "train")


def test_real_dvc_reports_the_remote_as_missing_from_remote_expects(tmp_path):
    """Real DVC (this venv's): a file and a directory output, a local remote, a fresh
    clone. Guards the format missing_from_remote relies on against DVC upgrades."""
    dvc = str(Path(sys.executable).parent / "dvc")
    run = partial(subprocess.run, check=True, capture_output=True, text=True)
    proj, remote, clone = tmp_path / "proj", tmp_path / "remote", tmp_path / "clone"
    proj.mkdir()
    remote.mkdir()
    for cmd in (["git", "init", "-q"], ["git", "config", "user.email", "t@example.invalid"],
                ["git", "config", "user.name", "t"], [dvc, "init", "-q"],
                [dvc, "remote", "add", "-d", "r", str(remote)]):  # fmt: skip
        run(cmd, cwd=proj)
    write_a = "open('a.txt','w').write('A')"
    write_b = "import os; os.makedirs('b', exist_ok=True); open('b/x','w').write('B')"
    (proj / "dvc.yaml").write_text(
        yaml.safe_dump(
            {
                "stages": {
                    "a": {"cmd": f'python -c "{write_a}"', "outs": ["a.txt"]},
                    "b": {"cmd": f'python -c "{write_b}"', "outs": ["b"]},
                }
            }
        )
    )
    run([dvc, "repro", "-q"], cwd=proj)
    run(["git", "add", "-A"], cwd=proj)
    run(["git", "commit", "-qm", "stages"], cwd=proj)
    run(["git", "clone", "-q", str(proj), str(clone)])
    lock = yaml.safe_load((clone / "dvc.lock").read_text())

    def missing(stage):
        out = run([dvc, "status", stage, "--cloud", "--json"], cwd=clone).stdout
        return pipeline.missing_from_remote(stage, json.loads(out.strip().splitlines()[-1]), lock)

    assert missing("a") == ["a.txt is not in the DVC remote"]  # nothing pushed yet
    assert missing("b") == ["b is not in the DVC remote"]
    run([dvc, "push", "-q"], cwd=proj)
    assert missing("a") == [] and missing("b") == []


def test_missing_data_alone_is_not_a_change():
    assert pipeline.changes_to_run("train", MISSING_DATA, lock_with(), RAW_DVC) == []
    assert pipeline.changes_to_run("train", {}, lock_with(), RAW_DVC) == []


def test_code_params_and_command_changes_run_the_stage():
    status = {
        "train": [
            {
                "changed deps": {
                    r"data\features\train.parquet": "deleted",
                    r"src\log_anomaly\training": "modified",
                    "params.yaml": {"train": "modified"},
                }
            },
            "changed command",
        ]
    }
    assert pipeline.changes_to_run("train", status, lock_with(), RAW_DVC) == [
        "src/log_anomaly/training modified",
        "params.yaml: train modified",
        "changed command",
    ]


def test_an_upstream_change_runs_the_stage():
    # features ran in an earlier task: its outs hash moved on, train's dep didn't
    lock = lock_with(features_out_md5="b" * 32)
    assert pipeline.changes_to_run("train", MISSING_DATA, lock, RAW_DVC) == [
        "data/features/train.parquet changed upstream (aaaaaaaa -> bbbbbbbb)"
    ]
    # new raw data: data/raw.dvc no longer matches what split was run on
    reasons = pipeline.changes_to_run("split", {}, lock_with(raw_in_split="o" * 32), RAW_DVC)
    assert reasons == ["data/raw changed upstream (oooooooo -> rrrrrrrr)"]


def test_a_stage_missing_from_the_lock_runs():
    lock = lock_with()
    del lock["stages"]["train"]
    assert pipeline.changes_to_run("train", {}, lock, RAW_DVC) == [
        "stage train has no dvc.lock entry"
    ]


def test_an_undecidable_stage_is_a_permanent_error(tmp_path):
    class Garbled:
        root = tmp_path

        def dvc(self, *args, **kwargs):
            return "not json"

        def lock(self):
            return "stages: {}"

    with pytest.raises(pipeline.PermanentError, match="can't decide"):
        pipeline.decide(Garbled(), "train")
    assert issubclass(pipeline.PermanentError, PipelineError)  # still a pipeline failure


def test_decide_reads_the_dvc_files_in_a_real_layout(tmp_path):
    # a clone has a .dvc/ folder, which also matches *.dvc: only files are read
    (tmp_path / ".dvc").mkdir()
    (tmp_path / ".dvc" / "config").write_text("[core]\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "raw.dvc").write_text(yaml.safe_dump(RAW_DVC["data/raw.dvc"]))

    class Clone:
        root = tmp_path

        def dvc(self, *args, **kwargs):
            if "--cloud" in args:  # every output is in the remote
                return json.dumps(IN_REMOTE)
            return "some DVC chatter\n" + json.dumps(MISSING_DATA)

        def lock(self):
            return yaml.safe_dump(lock_with())

    assert pipeline.decide(Clone(), "train") == []
    (tmp_path / "data" / "raw.dvc").write_text(
        yaml.safe_dump({"outs": [{"path": "raw", "md5": "n" * 32 + ".dir"}]})
    )
    assert pipeline.decide(Clone(), "split")  # a new raw dataset: split must run


def test_restored_from_the_run_cache():
    assert stage_status(
        "Stage 'train' is cached - skipping run, checking out outputs", "train"
    ) == ("cached")
    out = pipeline.register(None, SHA, {"status": "cached"}, "k", "r", "main")
    assert out["outcome"] == "up to date" and "run cache" in out["message"]


def test_the_train_stage_depends_on_exactly_the_model_code_packaging_and_training():
    from log_anomaly.packaging import MODEL_CODE_FILES

    deps = yaml.safe_load((ROOT / "dvc.yaml").read_text(encoding="utf-8"))["stages"]["train"]
    code = {d for d in deps["deps"] if d.startswith("src/")}
    expected = {f"src/log_anomaly/{e}" for e in MODEL_CODE_FILES if e != "__init__.py"}
    assert code == expected | {"src/log_anomaly/packaging.py", "src/log_anomaly/training"}


# EKS: S3 through Pod Identity, the DVC remote at the account's bucket


def test_env_without_keys_sets_region_only(tmp_path):
    s = Settings("unused", tmp_path, Path(sys.executable).parent, "http://mlflow.invalid:5000",
                 None, None, None, region="us-west-2", dvc_url="s3://acct-dvc")  # fmt: skip
    env = s.env()
    assert env["AWS_DEFAULT_REGION"] == "us-west-2"
    assert "AWS_ACCESS_KEY_ID" not in env and "AWS_SECRET_ACCESS_KEY" not in env


def test_env_with_keys_passes_them(tmp_path):
    env = settings(tmp_path).env()
    assert env["AWS_ACCESS_KEY_ID"] == "key" and env["AWS_SECRET_ACCESS_KEY"] == "secret"


def test_checkout_on_eks_makes_the_bucket_the_default_remote(tmp_path, repo):
    origin, sha = repo
    s = Settings(origin.as_uri(), tmp_path / "workspaces", Path(sys.executable).parent,
                 "http://mlflow.invalid:5000", None, None, None, region="us-west-2",
                 dvc_url="s3://acct-dvc")  # fmt: skip
    branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=origin, capture_output=True, text=True
    ).stdout.strip()
    with pipeline.workspace(s, branch, "t") as ws:
        assert ws.sha == sha
        local = (ws.root / ".dvc" / "config.local").read_text()
    assert "remote = eks" in local
    assert "url = s3://acct-dvc" in local and "region = us-west-2" in local
    assert "endpointurl" not in local


# force_all: every stage runs (a new account)


def test_forced_by():
    assert pipeline.forced_by("split", force_train=False, force_all=False) is None
    assert pipeline.forced_by("train", force_train=True, force_all=False) == "force_train"
    assert pipeline.forced_by("split", force_train=True, force_all=False) is None
    for stage in pipeline.STAGES:
        assert pipeline.forced_by(stage, force_train=False, force_all=True) == "force_all"


def test_force_all_gets_its_own_key_and_leaves_earlier_keys_alone():
    plain = pipeline_key(SHA, b"raw", b"params", False)
    assert pipeline_key(SHA, b"raw", b"params", False, force_all=False) == plain
    assert pipeline_key(SHA, b"raw", b"params", False, force_all=True) != plain
    assert pipeline_key(SHA, b"raw", b"params", True, force_all=True) != pipeline_key(
        SHA, b"raw", b"params", True
    )


def test_resolve_ref_carries_force_all(tmp_path, repo):
    origin, sha = repo
    s = settings(tmp_path, origin.as_uri())
    branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=origin, capture_output=True, text=True
    ).stdout.strip()
    resolved = pipeline.resolve_ref(s, branch, force_train=False, force_all=True)
    assert resolved["force_all"] is True
    assert resolved["key"] == pipeline_key(
        sha, (origin / "data/raw.dvc").read_bytes(), (origin / "params.yaml").read_bytes(),
        False, force_all=True,
    )  # fmt: skip


def test_run_stage_forced_runs_without_asking_dvc(tmp_path, monkeypatch):
    """A forced stage never calls decide(); it pulls, runs with --force and pushes."""
    calls = []

    class FakeWs:
        root = tmp_path

        def write_lock(self, lock):
            pass

        def read(self, path):
            return b"stages:\n  split:\n    cmd: x\n    deps: [data/raw]\n    outs: [data/splits]\n"

        def dvc(self, *args, **kwargs):
            calls.append(args)
            return "Running stage 'split'"

        def lock(self):
            return "lock"

    from contextlib import contextmanager

    @contextmanager
    def fake_workspace(*a, **k):
        yield FakeWs()

    monkeypatch.setattr(pipeline, "workspace", fake_workspace)
    monkeypatch.setattr(pipeline, "decide", lambda ws, stage: pytest.fail("decide() called"))
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "raw.dvc").write_text("outs: []\n")
    result = pipeline.run_stage(settings(tmp_path), SHA, "split", "lock", force="force_all")
    assert result["status"] == "ran"
    assert ("pull", "data/raw") in calls
    assert any(c[:4] == ("repro", "--single-item", "split", "--force") for c in calls)
    assert ("push", "split") in calls
