"""Promote a registered version to `champion`, or roll back to the previous one.

    MLFLOW_TRACKING_URI=http://127.0.0.1:5000 python scripts/promote.py --version N
    MLFLOW_TRACKING_URI=http://127.0.0.1:5000 python scripts/promote.py --rollback

`--version N` shows the version next to the current champion (metrics, gate
results, lineage), asks y/N, then:

- records the current champion on vN as the tag `previous_champion` (for rollback),
- points the alias `champion` at vN,
- removes the alias `challenger` if it pointed at vN.

Versions that didn't pass the gates (tag `gate_result` other than "pass") are
refused. `--rollback` points `champion` back at the current champion's
`previous_champion`, after confirmation.

There is deliberately no way to skip the question (no `--yes`): promotion is
the human gate. Tests pass a `confirm` function to `promote` and `rollback`.

This is promotion on the local Compose stack. On kind and EKS, promotion is a PR
that pins the version (scripts/propose_model.sh) followed by an Argo Rollouts canary,
and the reconcile CronJob (log_anomaly.registry.reconcile) moves `champion` once the
rollout is complete; rollback reverts the pin.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable

from log_anomaly.registry.register import CHALLENGER, CHAMPION, MODEL_NAME, alias_version

ROWS = (
    ("aliases", None),
    ("run_id", "run_id"),
    ("held-out F1", "heldout_f1"),
    ("held-out precision", "heldout_precision"),
    ("held-out recall", "heldout_recall"),
    ("held-out FPR", "heldout_fpr"),
    ("threshold", "threshold"),
    ("gate_result", "gate_result"),
    ("gate_quality", "gate_quality"),
    ("gate_champion", "gate_champion"),
    ("gate_champion_path", "gate_champion_path"),
    ("gate_reproducibility", "gate_reproducibility"),
    ("gate_lineage", "gate_lineage"),
    ("git_sha", "git_sha"),
    ("dvc_md5_features_train", "dvc_md5_features_train"),
    ("dvc_md5_features_heldout", "dvc_md5_features_heldout"),
    ("dvc_md5_parser", "dvc_md5_parser"),
    ("parser_version", "parser_version"),
    ("previous_champion", "previous_champion"),
)
NONE = "none"


def _cell(mv, key: str | None) -> str:
    if mv is None:
        return "-"
    if key is None:
        return ", ".join(mv.aliases) or "-"
    value = mv.tags.get(key, "-")
    if key == "heldout_fpr" and value != "-":
        return f"{float(value):.4%}"
    if key.startswith("heldout_") and value != "-":
        return f"{float(value):.4f}"
    return value


def side_by_side(left, right, left_title: str, right_title: str) -> str:
    width = max(len(name) for name, _ in ROWS)
    lines = [f"{'':{width}}  {left_title:42}  {right_title}"]
    for name, key in ROWS:
        lines.append(f"{name:{width}}  {_cell(left, key):42}  {_cell(right, key)}")
    return "\n".join(lines)


def ask(prompt: str) -> bool:
    return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")


def promote(client, version: str, confirm: Callable[[str], bool] = ask, out=print) -> int:
    from mlflow.exceptions import MlflowException

    try:
        mv = client.get_model_version(MODEL_NAME, version)
    except MlflowException:
        out(f"error: {MODEL_NAME} v{version} doesn't exist")
        return 2
    if mv.tags.get("gate_result") != "pass":
        out(
            f"refused: v{version} didn't pass the gates "
            f"(gate_result={mv.tags.get('gate_result', 'missing')})"
        )
        return 1
    version = str(mv.version)
    champion = alias_version(client, CHAMPION)
    if champion is not None and str(champion.version) == version:
        out(f"v{version} is already the champion: nothing to do")
        return 0

    out(
        side_by_side(
            mv,
            champion,
            f"candidate v{version}",
            f"champion v{champion.version}" if champion else "champion (none)",
        )
    )
    if not confirm(f"Promote {MODEL_NAME} v{version} to {CHAMPION}?"):
        out("not promoted")
        return 1
    previous = str(champion.version) if champion else NONE
    client.set_model_version_tag(MODEL_NAME, version, "previous_champion", previous)
    client.set_registered_model_alias(MODEL_NAME, CHAMPION, version)
    challenger = alias_version(client, CHALLENGER)
    cleared = challenger is not None and str(challenger.version) == version
    if cleared:
        client.delete_registered_model_alias(MODEL_NAME, CHALLENGER)
    out(
        f"{CHAMPION} -> v{version} (previous_champion: {previous})"
        + (f"; {CHALLENGER} cleared" if cleared else "")
    )
    return 0


def rollback(client, confirm: Callable[[str], bool] = ask, out=print) -> int:
    champion = alias_version(client, CHAMPION)
    if champion is None:
        out("error: there is no champion to roll back")
        return 2
    previous = champion.tags.get("previous_champion", NONE)
    if previous == NONE:
        out(f"refused: champion v{champion.version} has no previous_champion to roll back to")
        return 1
    target = client.get_model_version(MODEL_NAME, previous)
    titles = f"champion v{champion.version}", f"roll back to v{previous}"
    out(side_by_side(champion, target, *titles))
    if not confirm(f"Point {CHAMPION} back at v{previous}?"):
        out("not rolled back")
        return 1
    client.set_registered_model_alias(MODEL_NAME, CHAMPION, previous)
    out(f"{CHAMPION} -> v{previous} (rolled back from v{champion.version})")
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    which = ap.add_mutually_exclusive_group(required=True)
    which.add_argument("--version")
    which.add_argument("--rollback", action="store_true")
    args = ap.parse_args(argv)
    if not os.environ.get("MLFLOW_TRACKING_URI"):
        sys.exit("set MLFLOW_TRACKING_URI")
    os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

    from mlflow import MlflowClient

    client = MlflowClient()
    code = rollback(client) if args.rollback else promote(client, args.version)
    sys.exit(code)


if __name__ == "__main__":
    main()
