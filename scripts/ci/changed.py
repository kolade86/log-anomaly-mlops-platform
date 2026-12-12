"""Which of the tests workflow's job groups a change touches.

    python scripts/ci/changed.py            in GitHub Actions: writes app=, deploy=,
                                            repo= (true/false) to $GITHUB_OUTPUT
    python scripts/ci/changed.py FILE...    locally: the groups these paths touch

The change: a pull request's own commits (the merge commit's first parent to it); a
push to a branch: everything since it left main (the merge base with origin/main).
Without a base (no main to compare with) every group runs.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

# Each group's files (regular expressions on repo-relative paths). The workflow and this
# script belong to every group: a change to them runs everything.
ALWAYS = [r"\.github/workflows/tests\.yml", r"scripts/ci/changed\.py"]
GROUPS = {
    # pytest tests/ and pre-commit: the application
    "app": [
        r"src/", r"tests/", r"dags/", r"docker/", r"scripts/[^/]+\.py", r"pyproject\.toml",
        r"requirements[^/]*\.txt", r"params\.yaml", r"dvc\.(yaml|lock)",
        r"\.pre-commit-config\.yaml",
    ],
    # charts, budget, promtool, amtool, dashboards: the Kubernetes and monitoring config
    "deploy": [
        r"deploy/", r"monitoring/", r"infra_tests/deploy/", r"compose\.yaml",
        r"docker/airflow/Dockerfile",  # the Airflow version the chart must match
        r"scripts/check_budget\.py", r"scripts/ci/alertmanager_config\.py",
        r"terraform/environments/dev/variables\.tf",  # the eks budget's node defaults
    ],
    # script modes, the workflows' rules, shellcheck, actionlint
    "repo": [
        r"scripts/", r"terraform/.*\.sh", r"docker/.*\.sh", r"\.github/", r"infra_tests/repo/",
        r"deploy/addons\.yaml",  # the workflows' tests read the pinned charts
    ],
}  # fmt: skip


def groups_for(paths: list[str]) -> dict[str, bool]:
    out = {}
    for group, patterns in GROUPS.items():
        rx = re.compile("|".join(f"(?:{p})" for p in ALWAYS + patterns))
        out[group] = any(rx.match(p) for p in paths)
    return out


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def changed_paths() -> list[str] | None:
    """The change's paths, or None when there's nothing to compare with."""
    try:
        if os.environ.get("GITHUB_EVENT_NAME") == "pull_request":
            base = "HEAD^1"  # actions/checkout checks out the PR's merge commit
        else:
            base = git("merge-base", "origin/main", "HEAD").strip()
        return [p for p in git("diff", "--name-only", base, "HEAD").splitlines() if p]
    except subprocess.CalledProcessError:
        return None


def main() -> int:
    paths = sys.argv[1:] if len(sys.argv) > 1 else changed_paths()
    groups = {g: True for g in GROUPS} if paths is None else groups_for(paths)
    lines = [f"{g}={'true' if on else 'false'}" for g, on in groups.items()]
    print("\n".join(lines) + ("\n(no base: every group runs)" if paths is None else ""))
    if "GITHUB_OUTPUT" in os.environ and len(sys.argv) == 1:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
