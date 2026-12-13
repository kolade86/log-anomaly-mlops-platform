"""Keep the `champion` alias on the version production actually serves (EKS, kind).

    python -m log_anomaly.registry.reconcile      a CronJob, every 2 minutes

Promotion is a merged PR that changes `api.modelVersion`; Argo Rollouts then runs a
canary. The registry must follow production, never lead it, so this job moves
`champion` only after a rollout is complete:

1. ask `/info` of the two Services Argo Rollouts manages: `api-stable` (the stable
   pods) and `api-canary` (the canary pods during a canary; the stable pods otherwise,
   and again after an abort);
2. if either isn't ready, or they serve different versions, a rollout is in progress
   (or can't be judged): do nothing;
3. both serve version V: if `champion` is already V, do nothing (idempotent);
   otherwise, provided V passed the gates (`gate_result=pass`), record the current
   champion on V as `previous_champion`, point `champion` at V, and clear
   `challenger` if it pointed at V (what scripts/promote.py does locally).

After an abort the canary Service points back at the stable pods, so both report
the old version, which is still `champion`: nothing changes. A rollback (git revert
of the pin) is a canary too, and `champion` follows it once it completes.

Standard library only: it runs in the monitor's image, which has no MLflow client;
it uses MLflow's REST API (the same three calls as promote.py).
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

MODEL_NAME = "log-anomaly-detector"
CHAMPION, CHALLENGER = "champion", "challenger"
NONE = "none"


@dataclass(frozen=True)
class Served:
    """What one Service's pods report: the loaded version, or why it can't be told."""

    version: str | None
    problem: str | None = None


def served(url: str, timeout: float = 5.0) -> Served:
    """The loaded model version behind `url` (GET /info), if its model is ready."""
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/info", timeout=timeout) as r:
            info = json.load(r)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return Served(None, f"{url}/info unreachable ({exc})")
    model = info.get("model") or {}
    loaded = model.get("loaded") or {}
    if model.get("status") != "ready" or not loaded.get("version"):
        return Served(None, f"{url}: model not ready ({model.get('reason', 'no reason')})")
    return Served(str(loaded["version"]))


class Registry:
    """The few MLflow REST calls needed (2.0 API), on MLFLOW_TRACKING_URI."""

    def __init__(self, base: str, timeout: float = 10.0):
        self.base, self.timeout = base.rstrip("/"), timeout

    def _call(self, method: str, path: str, params: dict | None = None, body: dict | None = None):
        url = f"{self.base}/api/2.0/mlflow/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read() or b"{}")

    def alias(self, alias: str) -> str | None:
        """The version an alias points at, or None if it doesn't exist."""
        try:
            got = self._call("GET", "registered-models/alias", {"name": MODEL_NAME, "alias": alias})
        except urllib.error.HTTPError as exc:
            # no such model: 404; no such alias: 400 "Registered model alias x not found."
            body = exc.read().decode(errors="replace")
            if exc.code == 404 or (exc.code == 400 and "not found" in body):
                return None
            raise
        return str(got["model_version"]["version"])

    def tags(self, version: str) -> dict[str, str]:
        got = self._call("GET", "model-versions/get", {"name": MODEL_NAME, "version": version})
        return {t["key"]: t["value"] for t in got["model_version"].get("tags", [])}

    def set_tag(self, version: str, key: str, value: str) -> None:
        body = {"name": MODEL_NAME, "version": version, "key": key, "value": value}
        self._call("POST", "model-versions/set-tag", body=body)

    def set_alias(self, alias: str, version: str) -> None:
        body = {"name": MODEL_NAME, "alias": alias, "version": version}
        self._call("POST", "registered-models/alias", body=body)

    def delete_alias(self, alias: str) -> None:
        self._call("DELETE", "registered-models/alias", body={"name": MODEL_NAME, "alias": alias})


def reconcile(registry, stable: Served, canary: Served) -> tuple[str, str]:
    """One pass. Returns (action, message): action is "set", "nothing" or "skipped"."""
    for name, s in (("stable", stable), ("canary", canary)):
        if s.version is None:
            return "skipped", f"can't tell what's served ({name}: {s.problem}): no change"
    if stable.version != canary.version:
        return "skipped", (
            f"a canary is in progress (stable v{stable.version}, canary v{canary.version}): "
            "no change until it completes"
        )
    version = stable.version
    champion = registry.alias(CHAMPION)
    if champion == version:
        return "nothing", f"{CHAMPION} is v{version}, which is what's served: nothing to do"
    gate = registry.tags(version).get("gate_result")
    if gate != "pass":
        return "skipped", (
            f"v{version} is served but its gate_result is {gate or 'missing'}: "
            f"{CHAMPION} stays v{champion or NONE} (only versions that passed the gates)"
        )
    previous = champion or NONE
    registry.set_tag(version, "previous_champion", previous)
    registry.set_alias(CHAMPION, version)
    cleared = registry.alias(CHALLENGER) == version
    if cleared:
        registry.delete_alias(CHALLENGER)
    return "set", (
        f"{CHAMPION} -> v{version} (previous_champion: {previous}; the rollout is complete)"
        + (f"; {CHALLENGER} cleared" if cleared else "")
    )


def main() -> int:
    base = os.environ.get("MLFLOW_TRACKING_URI")
    if not base:
        print("set MLFLOW_TRACKING_URI", file=sys.stderr)
        return 2
    stable = served(os.environ.get("STABLE_URL", "http://api-stable:8000"))
    canary = served(os.environ.get("CANARY_URL", "http://api-canary:8000"))
    action, message = reconcile(Registry(base), stable, canary)
    print(json.dumps({"action": action, "message": message}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
