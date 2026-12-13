"""Render kube-prometheus-stack's Alertmanager configuration, as installed, for amtool.

    python scripts/ci/alertmanager_config.py <env> <out-dir>

Renders the pinned chart (deploy/addons.yaml) with its values for <env> (kind or eks; on
EKS with example values for what Terraform passes: the SNS topic and region), takes the
configuration Secret the chart writes for the operator, and saves alertmanager.yaml and
its template files in <out-dir>, the templates path pointed at <out-dir> (amtool reads it
from there). The tests workflow runs `amtool check-config` on the result.
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import check_budget as budget  # noqa: E402  (same render: chart, versions, values)

SECRET = "alertmanager-kube-prometheus-stack-alertmanager"


def render(env: str) -> dict[str, str]:
    """The files of Alertmanager's configuration Secret, by name."""
    for name, docs in budget.render_bootstrap(env):
        if name != "kube-prometheus-stack":
            continue
        for d in docs:
            if d.get("kind") == "Secret" and d["metadata"]["name"] == SECRET:
                return {k: base64.b64decode(v).decode() for k, v in d["data"].items()}
    raise SystemExit(f"{env}: no Secret {SECRET} in the rendered chart")


def main() -> None:
    env, out = sys.argv[1], Path(sys.argv[2])
    budget.configure(env)
    files = render(env)
    out.mkdir(parents=True, exist_ok=True)
    config = yaml.safe_load(files.pop("alertmanager.yaml"))
    # the operator mounts the Secret at /etc/alertmanager/config: here, it's <out-dir>
    config["templates"] = ["*.tmpl"]
    (out / "alertmanager.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
    for name, text in files.items():
        (out / name).write_text(text)
    print(f"{env}: {out / 'alertmanager.yaml'} and {sorted(files) or 'no templates'}")


if __name__ == "__main__":
    main()
