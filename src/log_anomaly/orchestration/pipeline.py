"""The training pipeline's steps, for the Airflow DAG: plain Python, no Airflow.

Every task works the same way, so it can later run in its own pod
(KubernetesExecutor) without a shared filesystem:

1. **Clone** the repository at an exact commit into a fresh workspace (only
   committed code runs).
2. **Receive `dvc.lock`** from the previous task (an XCom, a few KB) and write it
   into the clone: it names the exact data versions the previous stages made.
3. **Run one DVC stage** (`dvc.yaml` stays the one definition of the commands).
   A dry run decides first: if DVC says the stage is up to date *and* every
   output its dvc.lock entry names is in the DVC remote, nothing is downloaded
   (a new account's empty bucket makes every stage run). Otherwise only the
   stage's data inputs are pulled from the object store, the stage runs, and its
   outputs are pushed back.
4. **Hand on** the updated `dvc.lock`, and delete the workspace, pass or fail.

Stage commands run in the pipeline virtualenv with the clone's `src/` first on
PYTHONPATH, so the commit's own code runs, not the code baked into the image.
Airflow's own settings (database URL, keys) are not passed to them.

Imports are stdlib and PyYAML only: the DAG file imports this module at parse
time, and Airflow's environment doesn't have the pipeline's dependencies.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import yaml

STAGES = ("split", "parse", "features", "train")
LOCK = "dvc.lock"
DVC_REMOTE = "objectstore"
DVC_REMOTE_EKS = "eks"  # added locally in each clone when Settings.dvc_url is set
# printed by log_anomaly.training.train when it logs to MLflow
RUN_ID_RE = re.compile(r"MLflow run ([0-9a-f]{32}) in experiment")
# pipeline outcomes that mean "this key is done": check_already_done skips them
PROCESSED = ("registered", "rejected", "already registered")
# the environment variable train.py reads its pipeline tags from (JSON)
RUN_TAGS_ENV = "LOG_ANOMALY_RUN_TAGS"


class PipelineError(RuntimeError):
    """A step failed (a command exited non-zero, or its output made no sense)."""


class PermanentError(PipelineError):
    """A failure that retrying can't fix: the DAG fails the task without retries."""


@dataclass(frozen=True)
class Settings:
    """Everything a task needs from its environment (Airflow connection and variables)."""

    repo_url: str
    workspace_root: Path
    venv_bin: Path  # the pipeline virtualenv's bin/ (python, dvc)
    mlflow_uri: str
    # The object store. Compose and kind: SeaweedFS at an endpoint, with keys. EKS: S3
    # itself, credentials from EKS Pod Identity (no endpoint, no keys), and the DVC
    # remote at the account's bucket (dvc_url).
    s3_endpoint: str | None
    s3_access_key: str | None
    s3_secret_key: str | None
    region: str = "us-east-1"
    dvc_url: str | None = None  # e.g. s3://<bucket>; None: the committed remote

    def env(self, src: Path | None = None) -> dict[str, str]:
        """The environment for pipeline commands. `src` goes first on PYTHONPATH."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("AIRFLOW")}
        env.update(
            PATH=f"{self.venv_bin}{os.pathsep}{env.get('PATH', '')}",
            MLFLOW_TRACKING_URI=self.mlflow_uri,
            AWS_DEFAULT_REGION=self.region,  # boto3 needs one, even for SeaweedFS
            MLFLOW_ENABLE_ARTIFACTS_PROGRESS_BAR="false",
            MLFLOW_DISABLE_AGENT_HINT="1",
            GIT_TERMINAL_PROMPT="0",
            PYTHONDONTWRITEBYTECODE="1",
        )
        if self.s3_access_key and self.s3_secret_key:
            env.update(AWS_ACCESS_KEY_ID=self.s3_access_key,
                       AWS_SECRET_ACCESS_KEY=self.s3_secret_key)  # fmt: skip
        env.pop("PYTHONPATH", None)
        if src is not None:
            env["PYTHONPATH"] = str(src)
        return env


# --- pure helpers -----------------------------------------------------------


def pipeline_key(
    git_sha: str,
    raw_dvc: bytes,
    params: bytes,
    force_train: bool,
    force_all: bool = False,
    ct_dvc: bytes | None = None,
) -> str:
    """The idempotency key: one per commit, data version, parameters and force flags.

    force_all and ct_dvc (data/ct.dvc, the published CT slice) only add to the key
    when given, so earlier keys stay what they were.
    """
    h = hashlib.sha256()
    parts = [
        git_sha.encode(),
        hashlib.sha256(raw_dvc).hexdigest().encode(),
        hashlib.sha256(params).hexdigest().encode(),
        b"force_train=1" if force_train else b"force_train=0",
    ]
    if force_all:
        parts.append(b"force_all=1")
    if ct_dvc is not None:
        parts.append(b"ct=" + hashlib.sha256(ct_dvc).hexdigest().encode())
    for part in parts:
        h.update(part + b"\0")
    return h.hexdigest()[:16]


def forced_by(stage: str, force_train: bool, force_all: bool) -> str | None:
    """Why a stage runs whatever DVC says, or None (DVC decides).

    force_all: every stage, whatever DVC and the remote say; force_train: the train stage
    only. A new account no longer needs force_all: a stage whose outputs aren't in the
    DVC remote runs anyway (missing_from_remote).
    """
    if force_all:
        return "force_all"
    if force_train and stage == "train":
        return "force_train"
    return None


def data_version(raw_dvc: bytes, ct_dvc: bytes | None = None) -> str:
    """The data's DVC hashes, shortened, for the summary: data/raw.dvc's, then
    data/ct.dvc's (the published CT slice) after a "+" when the commit has one."""
    version = yaml.safe_load(raw_dvc)["outs"][0]["md5"][:8]
    if ct_dvc is not None:
        version += "+" + yaml.safe_load(ct_dvc)["outs"][0]["md5"][:8]
    return version


def stage_data_deps(dvc_yaml: dict, stage: str, dvc_files: set[str]) -> list[str]:
    """The stage's dependencies that live in the object store, not in Git.

    That's anything another stage writes, or anything tracked by a .dvc file
    (data/raw). Code dependencies come with the clone.
    """
    stages = dvc_yaml["stages"]
    produced = {
        list(o)[0] if isinstance(o, dict) else o
        for name, s in stages.items()
        if name != stage
        for key in ("outs", "metrics")
        for o in s.get(key, [])
    }
    deps = stages[stage].get("deps", [])
    return [d for d in deps if d in produced or f"{d}.dvc" in dvc_files]


def stage_status(output: str, stage: str) -> str:
    """ "ran", "cached" (outputs restored from DVC's run cache) or "skipped", from `dvc repro`."""
    if f"Running stage '{stage}'" in output:
        return "ran"
    if f"Stage '{stage}' is cached" in output:
        return "cached"
    if f"Stage '{stage}' didn't change" in output:
        return "skipped"
    raise PermanentError(f"can't tell from DVC's output whether stage {stage!r} ran")


def _hashes(entries) -> dict[str, str | None]:
    return {e["path"]: e.get("md5") for e in entries or []}


def changes_to_run(stage: str, status: dict, lock: dict, dvc_files: dict[str, dict]) -> list[str]:
    """Why `stage` must run (an empty list: it's up to date), without its data present.

    `status` is `dvc status <stage> --json` in a clone where no data was pulled.
    There, a data input or output shows as "deleted" or "not in cache": that's
    expected (the data is in the object store) and not a change. What does count:

    - a code or params dependency DVC reports modified (or new), a changed
      command, or anything else DVC reports;
    - a data input whose hash in this stage's dvc.lock entry differs from the
      hash its producer recorded (an upstream stage's outputs in dvc.lock, or a
      .dvc file): an upstream stage ran, so this one must too;
    - no dvc.lock entry for the stage at all.

    `dvc_files` maps each .dvc file (posix path) to its parsed content.
    """
    entry = lock.get("stages", {}).get(stage)
    if entry is None:
        return [f"stage {stage} has no dvc.lock entry"]
    reasons = []
    for item in status.get(stage, []):
        if isinstance(item, str):  # e.g. "changed command", "always changed"
            reasons.append(item)
            continue
        for path, change in item.get("changed deps", {}).items():
            path = path.replace("\\", "/")
            if isinstance(change, dict):  # params: {"train": "modified"}
                reasons += [f"{path}: {k} {v}" for k, v in change.items()]
            elif change != "deleted":
                reasons.append(f"{path} {change}")
    produced: dict[str, str | None] = {}
    for name, other in lock.get("stages", {}).items():
        if name != stage:
            produced.update(_hashes(other.get("outs")))
    for dvc_file, content in dvc_files.items():
        base = dvc_file.rsplit("/", 1)[0] if "/" in dvc_file else ""
        for out in content.get("outs", []):
            produced[f"{base}/{out['path']}" if base else out["path"]] = out.get("md5")
    for path, md5 in _hashes(entry.get("deps")).items():
        if path in produced and produced[path] != md5:
            reasons.append(
                f"{path} changed upstream ({(md5 or '-')[:8]} -> {(produced[path] or '-')[:8]})"
            )
    return reasons


def missing_from_remote(stage: str, cloud_status: dict, lock: dict) -> list[str]:
    """The stage's outputs (from its dvc.lock entry) not confirmed in the DVC remote.

    `cloud_status` is `dvc status <stage> --cloud --json` in a fresh clone (no local
    cache). There, an output that IS in the remote shows as "deleted" (missing
    locally only); a file the remote lacks shows as "missing"; a directory whose
    .dir listing the remote lacks doesn't show at all. So each output needs a
    positive "deleted" for itself or every file in it; anything else means it's
    missing, and the stage must run. Never assumed present.
    """
    entry = lock.get("stages", {}).get(stage) or {}
    found = {path.replace("\\", "/"): state for path, state in cloud_status.items()}
    reasons = []
    for out in _hashes(entry.get("outs")):
        states = [st for path, st in found.items() if path == out or path.startswith(out + "/")]
        if not states or any(st != "deleted" for st in states):
            reasons.append(f"{out} is not in the DVC remote")
    return reasons


def capture_run_id(output: str) -> str:
    """The MLflow run ID the train stage logged (exactly one expected)."""
    found = set(RUN_ID_RE.findall(output))
    if len(found) != 1:
        raise PipelineError(f"expected one MLflow run ID in the train output, found {len(found)}")
    return found.pop()


@dataclass(frozen=True)
class Outcome:
    """How the register task ended. Every outcome here is a success for Airflow."""

    outcome: str  # registered | rejected | already registered | up to date
    message: str
    run_id: str | None = None
    version: str | None = None


def outcome_from_register(exit_code: int, record: dict | None) -> Outcome:
    """Map `log_anomaly.registry.register`'s exit code and outcome file to an Outcome.

    Registered, already registered and rejected are normal outcomes. Anything
    else (exit code 2, a crash, a missing or inconsistent record) is an error.
    """
    record = record or {}
    kind, version, run_id = record.get("outcome"), record.get("version"), record.get("run_id")
    if exit_code == 0 and kind == "registered":
        return Outcome(kind, f"registered v{version} (challenger)", run_id, version)
    if exit_code == 0 and kind == "already registered":
        return Outcome(kind, f"already registered as v{version}", run_id, version)
    if exit_code == 1 and kind == "rejected":
        reasons = "; ".join(record.get("reasons") or []) or "no reasons given"
        return Outcome(kind, f"rejected ({reasons})", run_id)
    detail = record.get("error") or f"outcome {kind!r}"
    raise PipelineError(f"registration failed: exit code {exit_code}, {detail}")


def summary_line(resolved: dict, stages: list[dict], outcome: dict | None, already: dict | None):
    """The one-line, plain-English summary of a DAG run."""
    head = (
        f"commit {resolved['git_sha'][:7]} ({resolved['git_ref']}), "
        f"data {resolved['data_version']}, key {resolved['key']}"
    )
    if already:
        return f"{head}: already processed: {already['outcome']} (run {already['run_id'][:8]})"
    ran = [s["stage"] for s in stages if s and s["status"] == "ran"]
    skipped = [s["stage"] for s in stages if s and s["status"] == "skipped"]
    cached = [s["stage"] for s in stages if s and s["status"] == "cached"]
    work = f"ran {', '.join(ran) or 'nothing'}; skipped {', '.join(skipped) or 'nothing'}"
    if cached:
        work += f"; restored from DVC's run cache {', '.join(cached)}"
    result = outcome["message"] if outcome else "no outcome"
    return f"{head}: {work}: {result}"


def retry_call(fn: Callable, attempts: int = 3, delay: float = 5.0, sleep=None):
    """Call fn, retrying a PipelineError with exponential backoff (for transient steps)."""
    sleep = sleep or time.sleep
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except PipelineError as e:
            if attempt == attempts:
                raise
            print(f"transient failure (attempt {attempt}/{attempts}), retrying: {e}")
            sleep(delay * 2 ** (attempt - 1))
    raise AssertionError("unreachable")


# --- the workspace ------------------------------------------------------------


class Workspace:
    """A fresh clone of the repository at one commit, deleted when the task ends."""

    def __init__(self, root: Path, settings: Settings):
        self.root = root
        self.settings = settings
        self.sha: str | None = None

    def run(
        self, cmd: list[str], code: bool = False, check: bool = True, extra_env: dict | None = None
    ):
        """Run a command in the workspace; `code` puts the clone's src/ on PYTHONPATH."""
        env = {**self.settings.env(self.root / "src" if code else None), **(extra_env or {})}
        start = time.perf_counter()
        proc = subprocess.run(cmd, cwd=self.root, env=env, capture_output=True, text=True)
        output = proc.stdout + proc.stderr
        print(f"$ {' '.join(cmd)}  ({time.perf_counter() - start:.1f} s, exit {proc.returncode})")
        print(output.rstrip())
        if check and proc.returncode != 0:
            tail = "\n".join(output.strip().splitlines()[-5:])
            raise PipelineError(f"{cmd[0]} {cmd[1]} failed (exit {proc.returncode}): {tail}")
        return proc.returncode, output

    def checkout(self, ref: str) -> str:
        self.run(["git", "init", "-q"])
        self.run(["git", "fetch", "-q", "--depth", "1", self.settings.repo_url, ref])
        self.run(["git", "checkout", "-q", "FETCH_HEAD"])
        self.sha = self.run(["git", "rev-parse", "HEAD"])[1].strip()
        # where the object store is from inside the platform (the committed config
        # points at localhost); credentials come from the environment, never a file
        if self.settings.dvc_url:  # EKS: the account's bucket, a local default remote
            self.dvc("remote", "add", "--local", "--force", "--default", DVC_REMOTE_EKS,
                     self.settings.dvc_url)  # fmt: skip
            self.dvc("remote", "modify", "--local", DVC_REMOTE_EKS, "region", self.settings.region)
        if self.settings.s3_endpoint:
            remote = DVC_REMOTE_EKS if self.settings.dvc_url else DVC_REMOTE
            self.dvc(
                "remote", "modify", "--local", remote, "endpointurl", self.settings.s3_endpoint
            )
        return self.sha

    def dvc(self, *args: str, code: bool = False, extra_env: dict | None = None) -> str:
        cmd = [str(self.settings.venv_bin / "dvc"), *args]
        return self.run(cmd, code=code, extra_env=extra_env)[1]

    def read(self, path: str) -> bytes:
        return (self.root / path).read_bytes()

    def write_lock(self, text: str | None) -> None:
        if text is not None:
            (self.root / LOCK).write_text(text, encoding="utf-8", newline="\n")

    def lock(self) -> str:
        return (self.root / LOCK).read_text(encoding="utf-8")


@contextmanager
def workspace(settings: Settings, ref: str, label: str, attempts: int = 1) -> Iterator[Workspace]:
    """A checked-out workspace that is always deleted afterwards.

    `attempts` > 1 retries the clone in process: only for the register task,
    which Airflow never retries. The other tasks rely on Airflow's retries.
    """
    settings.workspace_root.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=f"{label}-", dir=settings.workspace_root))
    try:
        ws = Workspace(root, settings)
        retry_call(lambda: ws.checkout(ref), attempts)
        yield ws
    finally:
        remove_tree(root)


def remove_tree(root: Path) -> None:
    """Delete a workspace, including read-only files (Git objects, DVC's cache)."""

    def make_writable_and_retry(func, path, _exc):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)

    shutil.rmtree(root, onexc=make_writable_and_retry)
    print(f"workspace {root.name} deleted")


# --- the steps the DAG calls --------------------------------------------------


def resolve_ref(
    settings: Settings, git_ref: str, force_train: bool, force_all: bool = False
) -> dict:
    """Clone the ref, pin it to a commit SHA, and compute the idempotency key."""
    with workspace(settings, git_ref, "resolve") as ws:
        raw_dvc, params = ws.read("data/raw.dvc"), ws.read("params.yaml")
        ct_path = ws.root / "data" / "ct.dvc"  # older commits have none
        ct_dvc = ct_path.read_bytes() if ct_path.is_file() else None
        return {
            "git_ref": git_ref,
            "git_sha": ws.sha,
            "force_train": force_train,
            "force_all": force_all,
            "key": pipeline_key(ws.sha, raw_dvc, params, force_train, force_all, ct_dvc),
            "data_version": data_version(raw_dvc, ct_dvc),
            "lock": ws.lock(),
        }


def run_stage(
    settings: Settings,
    git_sha: str,
    stage: str,
    lock: str,
    force: str | None = None,
    run_tags: dict | None = None,
):
    """One DVC stage in a fresh clone: decide, pull its inputs, run, push its outputs.

    `force` (forced_by): why the stage runs whatever DVC says; None lets DVC decide.
    `run_tags` (pipeline_key, airflow_dag_run_id, git_ref) reach train.py through
    RUN_TAGS_ENV, so the MLflow run carries them from the moment it is created.
    """
    start = time.perf_counter()
    with workspace(settings, git_sha, stage) as ws:
        ws.write_lock(lock)
        flags = ["--force"] if force else []
        reasons = [force] if force else decide(ws, stage)
        result = {"stage": stage, "status": "skipped", "run_id": None, "lock": lock}
        if not reasons:
            print(f"stage {stage}: up to date, skipped (nothing downloaded)")
        else:
            print(f"stage {stage}: runs because: {'; '.join(reasons)}")
            dvc_yaml = yaml.safe_load(ws.read("dvc.yaml"))
            dvc_files = {str(p.relative_to(ws.root).as_posix()) for p in ws.root.rglob("*.dvc")}
            deps = stage_data_deps(dvc_yaml, stage, dvc_files)
            if deps:
                ws.dvc("pull", *deps)  # transient: Airflow retries the task
            extra = {RUN_TAGS_ENV: json.dumps(run_tags)} if run_tags else None
            output = ws.dvc("repro", "--single-item", stage, *flags, code=True, extra_env=extra)
            status = stage_status(output, stage)
            if status == "skipped":
                # with its data present DVC found nothing to do: trust DVC
                print(f"stage {stage}: DVC found it up to date once its inputs were pulled")
            else:
                ws.dvc("push", stage)
                result.update(status=status, lock=ws.lock())
                if status == "ran" and stage == "train":
                    result["run_id"] = capture_run_id(output)
                print(f"stage {stage}: {status} and pushed its outputs")
    result["seconds"] = round(time.perf_counter() - start, 1)
    return result


def json_object(output: str) -> dict:
    """The JSON object in a `dvc ... --json` output: the last line that is one.

    The output is stdout and stderr together, and DVC's warnings (e.g. "Some of the
    cache files do not exist neither locally nor on remote", on a new account) can come
    before or after the JSON line. ValueError if no line is a JSON object.
    """
    for line in reversed(output.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                found = json.loads(line)
            except ValueError:
                continue
            if isinstance(found, dict):
                return found
    raise ValueError(f"no JSON object in the output: {output.strip()[-200:]!r}")


def decide(ws: Workspace, stage: str) -> list[str]:
    """Why the stage must run (empty: up to date), from `dvc status` and dvc.lock,
    then, if that finds nothing, from `dvc status --cloud`: the outputs must be in
    the DVC remote, or a later stage (or a new account) couldn't pull them.

    A garbled answer is deterministic, so it's a PermanentError: retrying won't
    help. A failed call to the remote (`dvc` exits non-zero) stays a
    PipelineError, which Airflow retries.
    """
    try:
        status = json_object(ws.dvc("status", stage, "--json"))
        dvc_files = {
            str(p.relative_to(ws.root).as_posix()): yaml.safe_load(p.read_text(encoding="utf-8"))
            for p in ws.root.rglob("*.dvc")
            if p.is_file()  # not the .dvc/ folder itself
        }
        lock = yaml.safe_load(ws.lock())
    except (PipelineError, OSError, ValueError, IndexError, yaml.YAMLError) as exc:
        raise PermanentError(f"stage {stage}: can't decide whether it must run: {exc}") from exc
    reasons = changes_to_run(stage, status, lock, dvc_files)
    if reasons:
        return reasons
    output = ws.dvc("status", stage, "--cloud", "--json")  # PipelineError: retried
    try:
        cloud = json_object(output)
    except ValueError as exc:
        raise PermanentError(f"stage {stage}: can't read `dvc status --cloud`: {exc}") from exc
    return missing_from_remote(stage, cloud, lock)


def find_processed(settings: Settings, key: str) -> dict | None:
    """The pipeline run already processed for this key, if any (via MLflow)."""
    found = _mlflow_ops(settings, "find", "--key", key)
    return found or None


def register(
    settings: Settings, git_sha: str, train: dict, key: str, dag_run_id: str, git_ref: str
) -> dict:
    """Gate and register this DAG run's training run, then tag it with the pipeline facts.

    Airflow never retries this task, so the gates run once; only the clone and
    the MLflow calls (transient, and safe to repeat) retry, in process.
    """
    if train["status"] != "ran":
        why = "restored from DVC's run cache" if train["status"] == "cached" else "up to date"
        return asdict(Outcome("up to date", f"no new model: the train stage was {why}"))
    run_id = train["run_id"]
    # an earlier try of train may have logged a run before it failed: retire it first
    retired = retry_call(
        lambda: _mlflow_ops(
            settings, "supersede", "--run-id", run_id, "--key", key, "--dag-run-id", dag_run_id
        )
    )
    for old in retired["superseded"]:
        print(f"run {old} from an earlier train try: marked FAILED, superseded by {run_id}")
    with workspace(settings, git_sha, "register", attempts=3) as ws:
        ws.write_lock(train["lock"])
        outcome_file = ws.root.parent / f"{ws.root.name}-outcome.json"
        try:
            cmd = [str(settings.venv_bin / "python"), "-m", "log_anomaly.registry.register"]
            cmd += ["--run-id", run_id, "--outcome-file", str(outcome_file), "--pull-missing"]
            exit_code, _ = ws.run(cmd, code=True, check=False)
            record = json.loads(outcome_file.read_text()) if outcome_file.exists() else None
        finally:
            outcome_file.unlink(missing_ok=True)
        outcome = outcome_from_register(exit_code, record)
        lock_file = ws.root / LOCK
        retry_call(
            lambda: _mlflow_ops(
                settings,
                "finalize",
                "--run-id",
                run_id,
                "--key",
                key,
                "--dag-run-id",
                dag_run_id,
                "--git-ref",
                git_ref,
                "--outcome",
                outcome.outcome,
                "--lock",
                str(lock_file),
            )  # fmt: skip
        )
    return asdict(outcome)


def _mlflow_ops(settings: Settings, *args: str) -> dict:
    """Run log_anomaly.orchestration.mlflow_ops in the pipeline virtualenv (it needs MLflow)."""
    cmd = [str(settings.venv_bin / "python"), "-m", "log_anomaly.orchestration.mlflow_ops", *args]
    proc = subprocess.run(cmd, env=settings.env(), capture_output=True, text=True)
    if proc.returncode != 0:
        raise PipelineError(f"mlflow_ops {args[0]} failed: {proc.stderr.strip()[-500:]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])
