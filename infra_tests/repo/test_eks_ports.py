"""scripts/eks_ports.sh refreshes the kubeconfig context on every run (offline).

A new sandbox account each session keeps the context name `log-anomaly-eks`: an old
entry pointed at the previous account's cluster ("no such host"). Fakes stand in for
`aws` (update-kubeconfig writes the new account's entry, with the real kubectl) and
`terraform` (the outputs); the real kubectl reads the kubeconfig. No AWS call is made:
PATH is built from the fakes and the shell's own utilities only (nothing inherited, no
$HOME/bin), and the test fails if `terraform`, `aws` or `kubectl` would resolve to
anything but a fake.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
OLD, NEW = "111111111111", "222222222222"  # example account IDs


GIT_USR_BIN = Path("C:/Program Files/Git/usr/bin")
FAKED = ("terraform", "aws", "kubectl")


def _bash() -> str | None:
    if os.name == "nt":
        # Git's plain bash, not the bin/bash.exe launcher (it puts $HOME/bin first on
        # PATH) and not WSL's
        bash = GIT_USR_BIN / "bash.exe"
        return str(bash) if bash.exists() else None
    return shutil.which("bash")


def _system_path() -> str:
    """Only the shell's utilities (coreutils, grep, sed): no tool folders."""
    return str(GIT_USR_BIN) if os.name == "nt" else "/usr/bin:/bin"


def _kubectl() -> str | None:
    found = shutil.which("kubectl")
    docker = Path("C:/Program Files/Docker/Docker/resources/bin/kubectl.exe")
    return found or (str(docker) if docker.exists() else None)


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\nset -eu\n" + body, newline="\n")
    path.chmod(0o755)


@pytest.mark.skipif(not _bash() or not _kubectl(), reason="needs bash and kubectl")
def test_the_context_is_refreshed_and_names_the_new_account(tmp_path):
    kubectl = Path(_kubectl()).as_posix()
    kubeconfig = tmp_path / "kubeconfig"
    # nothing of the caller's AWS setup (credentials, profile, region)
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env["KUBECONFIG"] = str(kubeconfig)
    arn = "arn:aws:eks:us-east-1:{}:cluster/log-anomaly"
    for args in (  # the previous session's context, same name, old account
        ["config", "set-cluster", arn.format(OLD), "--server", "https://old.invalid"],
        ["config", "set-context", "log-anomaly-eks", "--cluster", arn.format(OLD)],
    ):
        subprocess.run([kubectl, *args], env=env, check=True, capture_output=True)

    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    calls = tmp_path / "aws-calls"
    _stub(
        bin_dir / "terraform",
        'case "$*" in\n'
        '  *"-raw region") echo us-east-1 ;;\n'
        '  *"-raw cluster_name") echo log-anomaly ;;\n'
        '  *"-raw kubernetes_version") echo 1.37 ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n",
    )
    _stub(
        bin_dir / "aws",
        f'echo "$*" >> "{calls.as_posix()}"\n'
        '[ "$1 $2" = "eks update-kubeconfig" ] || exit 1\n'
        f'"$KUBECTL" config set-cluster "{arn.format(NEW)}" --server https://new.invalid'
        " >/dev/null\n"
        f'"$KUBECTL" config set-context log-anomaly-eks --cluster "{arn.format(NEW)}" >/dev/null\n',
    )
    # the real kubectl (by its full path) for `version` and `config`; no cluster: no
    # namespaces to forward
    _stub(
        bin_dir / "kubectl",
        f'case "$1" in version|config) exec "{kubectl}" "$@" ;; esac\nexit 0\n',
    )
    home = tmp_path / "home"
    home.mkdir()
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{_system_path()}",  # the fakes first, nothing inherited
        HOME=str(home),
        KUBECTL=(bin_dir / "kubectl").as_posix(),
        TMPDIR=tmp_path.as_posix(),
    )
    # the guard: a real terraform or aws must be impossible to reach
    # bash itself compares each tool's folder with the fakes' (paths are spelt differently
    # on each side under Git for Windows)
    where = (
        'fakes=$(cd "$0" && pwd -P); for t in "$@"; do p=$(type -P "$t") || p=none; '
        '[ "$(cd "$(dirname "$p")" 2>/dev/null && pwd -P)" = "$fakes" ] && echo "fake:$t" '
        '|| echo "REAL:$t:$p"; done'
    )
    found = subprocess.run(
        [_bash(), "-c", where, str(bin_dir), *FAKED],
        env=env, capture_output=True, text=True, check=True,
    ).stdout.split()  # fmt: skip
    assert found == [f"fake:{t}" for t in FAKED], f"refusing to run, not all fakes: {found}"

    proc = subprocess.run(
        [_bash(), "scripts/eks_ports.sh"], cwd=ROOT, env=env, capture_output=True, text=True
    )
    out = proc.stdout + proc.stderr
    refresh = "eks update-kubeconfig --name log-anomaly --region us-east-1 --alias log-anomaly-eks"
    assert refresh in calls.read_text()
    assert f"context log-anomaly-eks -> cluster log-anomaly, account {NEW}, us-east-1" in out
    assert OLD not in out
    assert proc.returncode == 1 and "nothing to forward" in out  # no namespaces (no cluster)
