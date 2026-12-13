"""Register a deliberately bad model, for the canary's abort test (stage 12).

    MLFLOW_TRACKING_URI=http://127.0.0.1:5000 python scripts/demo_bad_model.py [--factor 0.5]

It copies the current `champion` and moves its threshold (halved by default: far more
blocks are flagged, so the canary's anomaly rate leaves the analysis's band), then
registers the copy as a new version under a new run, tagged:

- `demo: bad-threshold`, `demo_copy_of: v<champion>`;
- `gate_result: bypassed-demo`, on the version and on its run: it never went through the
  gates, and says so.

No alias is set. scripts/propose_model.sh refuses the version unless --allow-demo.

The API refuses it as well: it serves only versions whose run has `gate_result=pass`
(log_anomaly.api.model_loader), and that check is not weakened for a demo. So pinned, this
version's canary pods never get ready, and Argo Rollouts aborts the rollout at its progress
deadline, not through the analysis (docs/runbook-eks.md, "Model release").
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

DEMO_TAG = "bad-threshold"
GATE = "bypassed-demo"


def make_demo(client, factor: float = 0.5, out=print) -> str:
    """Copy the champion with its threshold times `factor`; returns the new version."""
    import json

    import mlflow

    from log_anomaly.registry.register import CHAMPION, MODEL_NAME, alias_version
    from log_anomaly.serving_model import CONFIG_FILE

    mv = alias_version(client, CHAMPION)
    if mv is None:
        raise SystemExit(f"{MODEL_NAME} has no {CHAMPION}: nothing to copy")
    champion = str(mv.version)
    run = client.get_run(mv.run_id)

    with tempfile.TemporaryDirectory(prefix="demo-bad-model-") as tmp:
        local = Path(
            mlflow.artifacts.download_artifacts(
                artifact_uri=f"models:/{MODEL_NAME}/{champion}", dst_path=tmp
            )
        )
        configs = list(local.rglob(CONFIG_FILE))
        if len(configs) != 1:
            raise SystemExit(f"expected one {CONFIG_FILE} in the model, found {len(configs)}")
        config = json.loads(configs[0].read_text(encoding="utf-8"))
        old = float(config["threshold"])
        new = old * factor
        config["threshold"] = new
        configs[0].write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

        demo = {
            "demo": DEMO_TAG,
            "demo_copy_of": f"v{champion}",
            "gate_result": GATE,
            "threshold": repr(new),
        }
        run_tags = {
            k: v
            for k, v in run.data.tags.items()
            if not k.startswith(("mlflow.", "gate_")) and k != "threshold"
        }
        experiment = run.info.experiment_id
        new_run = client.create_run(
            experiment, run_name=f"demo-{DEMO_TAG}-of-v{champion}", tags={**run_tags, **demo}
        )
        client.log_artifacts(new_run.info.run_id, str(local), "model")
        client.set_terminated(new_run.info.run_id)

    version_tags = {
        k: v
        for k, v in mv.tags.items()
        if not k.startswith("gate_") and k not in ("previous_champion", "run_id")
    }
    version_tags.update(demo, run_id=new_run.info.run_id)
    created = client.create_model_version(
        MODEL_NAME,
        source=f"{new_run.info.artifact_uri}/model",
        run_id=new_run.info.run_id,
        tags=version_tags,
        description=(
            f"DEMO, not for production: v{champion} with its threshold moved from "
            f"{old:.4f} to {new:.4f} (x{factor:g}), for the canary abort test. "
            f"gate_result={GATE}: it never went through the gates."
        ),
    )
    out(
        f"registered {MODEL_NAME} v{created.version}: a copy of v{champion} (champion) with "
        f"threshold {old:.4f} -> {new:.4f}; tags demo={DEMO_TAG}, gate_result={GATE}"
    )
    out(
        "note: the API serves only versions whose run passed the gates, so it refuses this "
        "one; pinned, its canary never gets ready and the rollout aborts at the deadline"
    )
    return str(created.version)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--factor", type=float, default=0.5, help="threshold multiplier (0.5)")
    args = ap.parse_args(argv)
    if not 0 < args.factor != 1:
        ap.error("--factor must be positive and not 1")
    if not os.environ.get("MLFLOW_TRACKING_URI"):
        ap.error("set MLFLOW_TRACKING_URI (scripts/eks_ports.sh or kind_ports.sh)")
    from mlflow import MlflowClient

    make_demo(MlflowClient(), args.factor)
    return 0


if __name__ == "__main__":
    sys.exit(main())
