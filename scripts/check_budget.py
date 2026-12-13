"""Check the platform's resource requests against t3.medium node pools.

    python scripts/check_budget.py --rendered [--env kind|eks]   # CI: renders every app (helm)
    python scripts/check_budget.py --live [--env kind|eks]       # the current kube context

Rendered: renders what the bootstrap installs (Terraform on EKS, scripts/kind_up.sh on
kind: the add-ons pinned in deploy/addons.yaml, and platform-base) and every Application
it installs (deploy/argocd/applications), with the same charts, versions and values, then
sums the pods' requests per node pool. Live: sums the requests of the pods running in the
cluster, per node and per pool.

Fails (exit 1) if:
- a container (init containers included) has no CPU or memory request, or no CPU or
  memory limit (live: only pods deployed from Git, not the cluster's own system pods);
- a pod requests more than one node's allocatable (it would stay Pending);
- a pool's requests exceed its nodes' allocatable.

Pools and sizes (--env, alias --profile):
- kind: deploy/kind/gen_config.py: 4 platform and 1 training node, each with a
  t3.medium's allocatable as kind emulates it (3,388,360 Ki, 1,930 m);
- eks: terraform/environments/dev (node counts, maxPods): a t3.medium's capacity
  less EKS's reservation, 255 Mi + 11 Mi x maxPods, and the 100 Mi eviction threshold
  (maxPods 30: 3,241,928 Ki), 1,930 m. EKS runs no control-plane node, but its add-ons
  run pods on the nodes: the rendered mode counts them (EKS_SYSTEM below).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
KUBE_VERSION = "1.37.0"
API_VERSIONS = ["monitoring.coreos.com/v1", "argoproj.io/v1alpha1"]
# kind's and Kubernetes' own pods, not deployed from Git (live mode doesn't require
# limits on them, but counts their requests)
SYSTEM_PODS = re.compile(
    r"^(kube-system/(coredns|etcd|kindnet|kube-apiserver|kube-controller-manager|kube-proxy"
    r"|kube-scheduler|aws-node|eks-pod-identity-agent|metrics-server)-|local-path-storage/)"
)


def _gen_config():
    spec = importlib.util.spec_from_file_location("gen_config", ROOT / "deploy/kind/gen_config.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GEN = _gen_config()
NODE_MEMORY = GEN.T3_MEDIUM_MEMORY_KI * 1024  # bytes (set per environment by configure())
NODE_CPU = GEN.T3_MEDIUM_CPU_M  # millicores
POOLS = {"platform": GEN.PLATFORM_WORKERS, "training": GEN.TRAINING_WORKERS}

# EKS: a t3.medium's memory capacity as the kubelet reports it, and the reservation
T3_MEDIUM_CAPACITY_KI = 3_943_368
TF_VARIABLES = ROOT / "terraform/environments/dev/variables.tf"
# Example values from Terraform for rendering EKS (it passes the real ones): the
# Applications' facts, and platform-base's
EKS_FACTS = {
    "region": "us-east-1",
    "ecrRegistry": "123456789012.dkr.ecr.us-east-1.amazonaws.com",
    "buckets": {"dvc": "log-anomaly-123456789012-dvc", "mlflow": "log-anomaly-123456789012-mlflow",
                "capture": "log-anomaly-123456789012-capture",
                "airflowLogs": "log-anomaly-123456789012-airflow-logs"},
    "secretStore": "aws-secrets-manager",
    "secretsPrefix": "log-anomaly/",
    "rdsMasterSecret": "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-example",
    "alb": {"inboundCidrs": ["203.0.113.0/24"]},  # enable_alb (stage 16): counted
}  # fmt: skip
EKS_PLATFORM = {
    "external": {"postgres": {"externalName": "log-anomaly.example.us-east-1.rds.amazonaws.com"}},
    "externalSecrets": {"store": "aws-secrets-manager", "region": "us-east-1",
                        "prefix": "log-anomaly/"},
}  # fmt: skip
# Terraform's values for kube-prometheus-stack on EKS: Alertmanager's SNS topic
EKS_ALERTING = {
    "alerting": {"snsTopicArn": "arn:aws:sns:us-east-1:123456789012:log-anomaly-alerts",
                 "region": "us-east-1"},
}  # fmt: skip
# Terraform's values for the AWS Load Balancer Controller (no IMDS for pods)
EKS_LB_CONTROLLER = {"clusterName": "log-anomaly", "region": "us-east-1",
                     "vpcId": "vpc-0123456789abcdef0"}  # fmt: skip
# What every node must run, and what the cluster must have (node and pod metrics, their
# default alerts): (namespace/name, kind, pools it must cover)
REQUIRED = [
    ("monitoring/kube-prometheus-stack-prometheus-node-exporter", "DaemonSet",
     ("platform", "training")),
    ("monitoring/kube-prometheus-stack-kube-state-metrics", "Deployment", ("platform",)),
]  # fmt: skip
ADDONS = yaml.safe_load((ROOT / "deploy/addons.yaml").read_text())
# EKS's managed add-ons: pods on our nodes that no chart of ours renders. Requests as the
# add-ons ship them for 1.37 (estimates where noted; --live measures the real ones).
#   name, kind, pool ("daemon": every node), replicas, cpu (m), memory (Mi)
EKS_SYSTEM = [
    ("kube-system/aws-node (vpc-cni)", "DaemonSet", "daemon", 1, 25, 0),
    ("kube-system/kube-proxy", "DaemonSet", "daemon", 1, 100, 0),
    ("kube-system/eks-pod-identity-agent", "DaemonSet", "daemon", 1, 25, 32),  # estimate
    ("kube-system/coredns", "Deployment", "platform", 2, 100, 70),
    ("kube-system/metrics-server (add-on)", "Deployment", "platform", 2, 100, 200),  # estimate
]


def _tf_default(name: str) -> int:
    text = TF_VARIABLES.read_text()
    m = re.search(rf'variable "{name}" \{{.*?default\s*=\s*(\d+)', text, re.S)
    if not m:
        raise SystemExit(f"{TF_VARIABLES}: no default for {name}")
    return int(m.group(1))


def eks_allocatable_ki(max_pods: int) -> int:
    return T3_MEDIUM_CAPACITY_KI - (255 + 11 * max_pods + 100) * 1024


def configure(env: str) -> None:
    """Node sizes and pool sizes for the environment."""
    global NODE_MEMORY, POOLS
    if env == "eks":
        NODE_MEMORY = eks_allocatable_ki(_tf_default("max_pods")) * 1024
        POOLS = {"platform": _tf_default("platform_node_count"),
                 "training": _tf_default("training_node_count")}  # fmt: skip


# --- quantities -------------------------------------------------------------------

_MEM = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "k": 10**3, "M": 10**6,
        "G": 10**9, "T": 10**12, "": 1}  # fmt: skip


def cpu_m(q) -> int:
    q = str(q)
    return int(q[:-1]) if q.endswith("m") else int(float(q) * 1000)


def mem_bytes(q) -> int:
    m = re.fullmatch(r"([0-9.]+)([KMGT]i?|k)?", str(q))
    if not m:
        raise ValueError(f"bad memory quantity {q!r}")
    return int(float(m.group(1)) * _MEM[m.group(2) or ""])


def mib(b: int) -> str:
    return f"{b / 2**20:,.0f} Mi"


# --- pods ---------------------------------------------------------------------------


@dataclass
class Pod:
    name: str  # namespace/workload (rendered) or namespace/pod (live)
    kind: str
    pool: str  # platform, training, or daemon (every node it tolerates)
    replicas: int
    cpu: int  # effective requests: max(sum of containers, largest init container)
    memory: int
    transient: bool = False  # a Job: runs, then frees its requests
    limits: tuple[int, int] = (0, 0)  # cpu (m), memory (bytes): the containers' sum
    daemon_pools: tuple[str, ...] = ()
    problems: list[str] = field(default_factory=list)


def _resources(container: dict) -> tuple[int, int, list[str]]:
    res = container.get("resources") or {}
    req, lim = res.get("requests") or {}, res.get("limits") or {}
    problems = [
        f"container {container.get('name')}: no {kind} {what}"
        for kind, d in (("request", req), ("limit", lim))
        for what in ("cpu", "memory")
        if what not in d
    ]
    return cpu_m(req.get("cpu", 0)), mem_bytes(req.get("memory", 0)), problems


def pod_limits(spec: dict) -> tuple[int, int]:
    """The containers' limits, summed (what the pod may use; init containers run first)."""
    cpu = mem = 0
    for c in spec.get("containers") or []:
        lim = (c.get("resources") or {}).get("limits") or {}
        cpu, mem = cpu + cpu_m(lim.get("cpu", 0)), mem + mem_bytes(lim.get("memory", 0))
    return cpu, mem


def pod_requests(spec: dict) -> tuple[int, int, list[str]]:
    cpu = mem = 0
    problems: list[str] = []
    for c in spec.get("containers") or []:
        c_cpu, c_mem, p = _resources(c)
        cpu, mem, problems = cpu + c_cpu, mem + c_mem, problems + p
    for c in spec.get("initContainers") or []:
        c_cpu, c_mem, p = _resources(c)
        cpu, mem, problems = max(cpu, c_cpu), max(mem, c_mem), problems + p
    return cpu, mem, problems


def tolerates_training(spec: dict) -> bool:
    for t in spec.get("tolerations") or []:
        if t.get("operator") == "Exists" and not t.get("key"):
            return True
        if t.get("key") == "pool" and t.get("value", "training") == "training":
            return True
    return False


def target_pool(spec: dict) -> str:
    selected = (spec.get("nodeSelector") or {}).get("pool")
    if selected:
        return selected
    # untainted pods can only land on platform nodes; a pod that tolerates the taint but
    # selects no pool could land on either: counted on platform
    return "platform"


# --- rendered mode ------------------------------------------------------------------


class _Loader(yaml.SafeLoader):
    """SafeLoader that reads a bare `=` (an enum value in some CRDs) as the string "=",
    as Kubernetes does, not as YAML 1.1's obsolete `value` tag."""


_Loader.add_constructor(
    "tag:yaml.org,2002:value", lambda loader, node: loader.construct_scalar(node)
)


def helm_template(args: list[str]) -> list[dict]:
    # --include-crds: charts' crds/ folders too, as Argo CD applies them
    cmd = ["helm", "template", *args, "--include-crds", "--kube-version", KUBE_VERSION]
    for api in API_VERSIONS:
        cmd += ["--api-versions", api]
    out = subprocess.run(
        cmd, check=True, capture_output=True, text=True, encoding="utf-8", cwd=ROOT
    ).stdout
    return [d for d in yaml.load_all(out, Loader=_Loader) if isinstance(d, dict)]


def _values_file(name: str, values: dict) -> str:
    """Inline values (Terraform's, an Application's valuesObject) as a file for helm."""
    path = ROOT / ".budget" / f"{name}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(values))
    return str(path)


def render_bootstrap(env: str) -> list[tuple[str, list[dict]]]:
    """What Terraform (EKS) or kind_up.sh (kind) installs: the add-ons and platform-base."""
    rendered = []
    for name, addon in ADDONS.items():
        if env not in addon["envs"]:
            continue
        args = [name, addon["chart"], "--repo", addon["repo"], "--version", str(addon["version"]),
                "-n", addon["namespace"]]  # fmt: skip
        for f in ("values.yaml", f"{env}.yaml"):
            if (ROOT / "deploy/values" / name / f).is_file():
                args += ["-f", f"deploy/values/{name}/{f}"]
        if env == "eks" and name == "kube-prometheus-stack":
            args += ["-f", _values_file(name, EKS_ALERTING)]  # after the files, as Terraform
        if env == "eks" and name == "aws-load-balancer-controller":
            args += ["-f", _values_file(name, EKS_LB_CONTROLLER)]
        rendered.append((name, helm_template(args)))
    args = ["platform-base", "deploy/charts/platform-base", "-n", "kube-system",
            "-f", f"deploy/charts/platform-base/values-{env}.yaml"]  # fmt: skip
    if env == "eks":
        args += ["-f", _values_file("platform-base", EKS_PLATFORM)]
    rendered.append(("platform-base", helm_template(args)))
    return rendered


def applications(env: str) -> list[dict]:
    """The Applications the bootstrap installs (deploy/argocd/applications)."""
    args = ["applications", "deploy/argocd/applications", "-n", "argocd", "--set", f"env={env}",
            "--set", "repoURL=https://example.invalid/repo.git"]  # fmt: skip
    if env == "eks":
        args += ["--set-json", f"facts={json.dumps(EKS_FACTS)}"]
    return [d for d in helm_template(args) if d.get("kind") == "Application"]


def render_application(app: dict) -> list[dict]:
    """An Application's resources, as Argo CD renders them: every source but the values ref."""
    name, spec = app["metadata"]["name"], app["spec"]
    ns = spec["destination"]["namespace"]
    docs = []
    for src in spec.get("sources") or [spec["source"]]:
        if "ref" in src:
            continue
        helm = src.get("helm") or {}
        release = helm.get("releaseName", name)
        values = [v.replace("$values/", "") for v in helm.get("valueFiles", [])]
        if "chart" in src:
            args = [release, src["chart"], "--repo", src["repoURL"],
                    "--version", src["targetRevision"], "-n", ns]  # fmt: skip
            args += [a for v in values for a in ("-f", v)]
        else:
            args = [release, src["path"], "-n", ns]
            args += [a for v in values for a in ("-f", f"{src['path']}/{v}")]
        # Terraform's values (EKS), after the value files
        inline = helm.get("valuesObject")
        if release == "log-anomaly":
            # count the API as serving, even where no model is pinned yet (EKS before
            # the first training run): the budget must hold once it is
            inline = {**(inline or {}), "api": {"modelVersion": "1"}}
        if inline:
            args += ["-f", _values_file(release, inline)]
        docs += helm_template(args)
    return docs


def render_apps(env: str, include_bootstrap: bool = True) -> list[tuple[str, list[dict]]]:
    """(name, resources) for the bootstrap's releases and for every Application."""
    rendered = render_bootstrap(env) if include_bootstrap else []
    for app in applications(env):
        rendered.append((app["metadata"]["name"], render_application(app)))
    return rendered


def reloader_resources(docs: list[dict]) -> dict:
    """The config-reloader sidecar's resources, from the operator's flags."""
    flags = {}
    for d in docs:
        if d.get("kind") != "Deployment":
            continue
        for c in d["spec"]["template"]["spec"]["containers"]:
            for a in c.get("args") or []:
                m = re.fullmatch(r"--config-reloader-(cpu|memory)-(request|limit)=(.+)", a)
                if m:
                    flags[(m.group(1), m.group(2))] = m.group(3)
    res: dict = {"requests": {}, "limits": {}}
    for (what, kind), v in flags.items():
        res["requests" if kind == "request" else "limits"][what] = v
    return res


def rendered_pods(env: str) -> list[Pod]:
    pods = []
    if env == "eks":
        for name, kind, pool, n, cpu, mem in EKS_SYSTEM:
            pod = Pod(name, kind, pool, n, cpu, mem * 2**20)
            if pool == "daemon":
                pod.daemon_pools = ("platform", "training")  # they tolerate every taint
            pods.append(pod)
    for app, docs in render_apps(env):
        reloader = reloader_resources(docs)
        for d in docs:
            kind, meta = d.get("kind"), d.get("metadata", {})
            name = f"{meta.get('namespace') or app}/{meta.get('name')}"
            if kind in ("Deployment", "StatefulSet", "DaemonSet", "Job", "Rollout"):
                spec = d["spec"]["template"]["spec"]
                replicas = 1 if kind in ("DaemonSet", "Job") else d["spec"].get("replicas", 1)
                if kind == "Rollout":
                    # at its peak: the canary at full size before the stable pods go
                    # (ALB weights: the last step), so twice its replicas
                    replicas *= 2
            elif kind == "CronJob":  # one Job at a time (Forbid); every 2 min: counted
                spec = d["spec"]["jobTemplate"]["spec"]["template"]["spec"]
                kind, replicas = "CronJob", 1
            elif kind in ("Prometheus", "Alertmanager"):  # pods the operator creates
                spec = {
                    "containers": [
                        {"name": kind.lower(), "resources": d["spec"].get("resources")},
                        {"name": "config-reloader", "resources": reloader},
                    ],
                    "nodeSelector": d["spec"].get("nodeSelector"),
                    "tolerations": d["spec"].get("tolerations"),
                }
                replicas = d["spec"].get("replicas", 1) * d["spec"].get("shards", 1)
            elif kind == "ConfigMap" and "pod_template_file.yaml" in (d.get("data") or {}):
                # the KubernetesExecutor's task pods: one at a time (the DAG is a chain,
                # max_active_runs=1), so one counts against its pool
                spec = yaml.safe_load(d["data"]["pod_template_file.yaml"])["spec"]
                kind, replicas = "TaskPod", 1
                name = f"{meta.get('namespace') or app}/task pod (KubernetesExecutor)"
            else:
                continue
            if replicas == 0:
                continue
            cpu, mem, problems = pod_requests(spec)
            pod = Pod(name, kind, target_pool(spec), replicas, cpu, mem,
                      transient=kind == "Job", problems=problems,
                      limits=pod_limits(spec))  # fmt: skip
            if kind == "DaemonSet":
                pod.pool = "daemon"
                pod.daemon_pools = (
                    ("platform", "training") if tolerates_training(spec) else ("platform",)
                )
            pods.append(pod)
    return pods


def missing_required(pods: list[Pod]) -> list[str]:
    errors = []
    for name, kind, pools in REQUIRED:
        found = [p for p in pods if p.name == name and p.kind == kind]
        if not found:
            errors.append(f"{name}: no {kind} rendered (node and pod metrics need it)")
        elif kind == "DaemonSet" and set(found[0].daemon_pools) != set(pools):
            errors.append(f"{name}: runs on {found[0].daemon_pools}, must cover {pools}")
    return errors


def report_rendered(pods: list[Pod]) -> list[str]:
    errors = [f"{p.name}: {x}" for p in pods for x in p.problems] + missing_required(pods)
    totals = {pool: [0, 0] for pool in POOLS}
    print(f"{'workload':58} {'kind':12} {'pool':9} {'n':>3} {'cpu':>7} {'memory':>9}"
          f"  {'limits (cpu, memory)':>20}")  # fmt: skip
    for p in sorted(pods, key=lambda p: (p.pool, -p.memory)):
        lim = f"{p.limits[0]:>6}m {mib(p.limits[1]):>9}" if any(p.limits) else ""
        print(f"{p.name:58} {p.kind:12} {p.pool:9} {p.replicas:>3} {p.cpu:>6}m "
              f"{mib(p.memory):>9}  {lim:>20}{'  (job)' if p.transient else ''}")  # fmt: skip
        if p.cpu > NODE_CPU or p.memory > NODE_MEMORY:
            errors.append(f"{p.name}: requests more than one node's allocatable (Pending)")
        if p.transient:
            continue
        if p.pool == "daemon":
            for pool in p.daemon_pools:
                totals[pool][0] += p.cpu * POOLS[pool]
                totals[pool][1] += p.memory * POOLS[pool]
        elif p.pool in totals:
            totals[p.pool][0] += p.cpu * p.replicas
            totals[p.pool][1] += p.memory * p.replicas
        else:
            errors.append(f"{p.name}: selects pool {p.pool!r}, which has no nodes")
    errors += summarize(totals)
    return errors


def summarize(totals: dict) -> list[str]:
    errors = []
    print(f"\n{'pool':9} {'nodes':>5} {'cpu requested':>22} {'memory requested':>26}  headroom")
    for pool, n in POOLS.items():
        cpu, mem = totals[pool]
        cap_cpu, cap_mem = n * NODE_CPU, n * NODE_MEMORY
        print(f"{pool:9} {n:>5} {cpu:>7}m / {cap_cpu:>6}m {cpu / cap_cpu:>4.0%} "
              f"{mib(mem):>10} / {mib(cap_mem):>9} {mem / cap_mem:>4.0%}  "
              f"{mib(cap_mem - mem)}")  # fmt: skip
        if cpu > cap_cpu or mem > cap_mem:
            errors.append(
                f"pool {pool} overflows: {cpu}m / {cap_cpu}m, {mib(mem)} / {mib(cap_mem)}"
            )
    return errors


# --- live mode ----------------------------------------------------------------------


def kubectl_json(*args: str) -> dict:
    kubectl = os.environ.get("KUBECTL", "kubectl")  # scripts/lib/eks.sh: one matching the cluster
    out = subprocess.run([kubectl, *args, "-o", "json"], check=True, capture_output=True,
                         text=True).stdout  # fmt: skip
    return json.loads(out)


def report_live() -> list[str]:
    nodes = {
        n["metadata"]["name"]: n["metadata"].get("labels", {}).get("pool", "control-plane")
        for n in kubectl_json("get", "nodes")["items"]
    }
    per_node = {n: [0, 0, 0] for n in nodes}  # cpu, memory, pods
    errors, pending = [], []
    for p in kubectl_json("get", "pods", "-A")["items"]:
        if p["status"].get("phase") in ("Succeeded", "Failed"):
            continue
        name = f"{p['metadata']['namespace']}/{p['metadata']['name']}"
        cpu, mem, problems = pod_requests(p["spec"])
        if not SYSTEM_PODS.match(name):
            errors += [f"{name}: {x}" for x in problems]
        node = p["spec"].get("nodeName")
        if not node:
            msg = next((c.get("message", "") for c in p["status"].get("conditions", [])
                        if c.get("reason") == "Unschedulable"), "")  # fmt: skip
            pending.append(f"{name}: Pending, {msg}")
            continue
        per_node[node][0] += cpu
        per_node[node][1] += mem
        per_node[node][2] += 1
    print(f"{'node':28} {'pool':13} {'pods':>4} {'cpu requested':>21} {'memory requested':>25}")
    totals = {pool: [0, 0] for pool in POOLS}
    for node, pool in sorted(nodes.items(), key=lambda kv: (kv[1], kv[0])):
        cpu, mem, n = per_node[node]
        print(f"{node:28} {pool:13} {n:>4} {cpu:>7}m / {NODE_CPU}m {cpu / NODE_CPU:>4.0%} "
              f"{mib(mem):>9} / {mib(NODE_MEMORY)} {mem / NODE_MEMORY:>4.0%}")  # fmt: skip
        if pool in totals:
            totals[pool][0] += cpu
            totals[pool][1] += mem
    errors += summarize(totals)
    for line in pending:
        print(line)
    return errors


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--rendered", action="store_true", help="render the charts (helm)")
    mode.add_argument("--live", action="store_true", help="the pods in the current cluster")
    p.add_argument("--env", "--profile", default="kind", choices=["kind", "eks"])
    a = p.parse_args()
    configure(a.env)
    nodes = sum(POOLS.values())
    print(f"{a.env}: {nodes} nodes, each {mib(NODE_MEMORY)} and {NODE_CPU}m allocatable\n")
    errors = report_rendered(rendered_pods(a.env)) if a.rendered else report_live()
    for e in errors:
        print(f"FAIL {e}", file=sys.stderr)
    print("\nbudget: " + ("FAIL" if errors else "OK"))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
