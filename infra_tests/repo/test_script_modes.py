"""Scripts run directly are executable in Git (100755); sourced libraries aren't.

Git on Windows (core.filemode=false) adds new files as 100644, and a runner then fails
with "Permission denied" (exit 126). The workflows call scripts through `bash`, so they
don't depend on the mode, but every script must still run as `scripts/<name>.sh`.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CALLED = re.compile(r"(?<![\w/.-])((?:scripts|terraform|docker)/[\w./-]+\.sh)\b")

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or not (ROOT / ".git").exists(), reason="needs a git checkout"
)


def fix(path: str) -> str:
    return f"run `git update-index --chmod=+x {path}`"


def git_modes() -> dict[str, str]:
    out = subprocess.run(
        ["git", "ls-files", "-s"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    modes = {}
    for line in out.splitlines():
        meta, path = line.split("\t", 1)
        modes[path] = meta.split()[0]
    return modes


def has_shebang(path: str) -> bool:
    with open(ROOT / path, "rb") as f:
        return f.read(2) == b"#!"


def test_every_script_with_a_shebang_is_executable():
    modes = git_modes()
    shell = [p for p in modes if p.endswith(".sh")]
    assert shell, "no shell scripts found"
    for path in shell:
        if path.startswith("scripts/lib/"):
            assert modes[path] == "100644", f"{path}: sourced only, should be 100644"
            assert not has_shebang(path), f"{path}: sourced only, should have no shebang"
        else:
            assert has_shebang(path), f"{path}: no shebang"
            assert modes[path] == "100755", f"{path}: {modes[path]}, {fix(path)}"


def test_scripts_called_from_workflows_and_scripts_are_executable():
    modes = git_modes()
    callers = [*(ROOT / ".github/workflows").glob("*.yml"),
               *[ROOT / p for p in modes if p.endswith(".sh")]]  # fmt: skip
    called = set()
    for caller in callers:
        for line in caller.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("#") or line.lstrip().startswith("- "):
                continue  # comments, and path filters in workflows
            called.update(m for m in CALLED.findall(line) if not m.startswith("scripts/lib/"))
    assert {
        "scripts/image_tag.sh",
        "scripts/ci/tf_env.sh",
        "terraform/bootstrap-backend.sh",
    } <= called
    for path in sorted(called):
        assert path in modes, f"{path} is called but not tracked"
        assert modes[path] == "100755", f"{path}: {modes[path]}, {fix(path)}"
