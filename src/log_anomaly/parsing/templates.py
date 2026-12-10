"""Log templates: learn them with Drain3 (fit), then match against them, frozen.

    python -m log_anomaly.parsing.templates     fit on data/splits/train.log,
                                                write artifacts/parser/

fit:   masks each line's content (block IDs, IPs, numbers; see params.yaml
       `parser:`), feeds every distinct masked content to Drain3 once, in the
       order first seen (a repeated message never changes Drain's templates),
       then gives the templates stable IDs E1..En: most frequent in train first,
       template text breaking ties. Same input, same IDs.

match: the frozen Parser loads the plain-JSON artifact and never adds a
       template. A content that fits no template is `unknown` (None), the drift
       and data-quality signal. A template token `<*>` matches any one token;
       when several templates fit, the one with the most literal tokens wins,
       then the lowest ID.

The artifact is plain JSON rather than Drain3's jsonpickle state, so the
serving side never unpickles anything, and doesn't need drain3 installed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path

import yaml

from log_anomaly.parsing.lines import parse_line
from log_anomaly.patterns import BLOCK_RE

WILDCARD = "<*>"
TEMPLATES_FILE = "templates.json"
PARSER_FILE = "parser.json"


def _dump(obj: dict, path: Path) -> None:
    """JSON with LF endings on every OS, so outputs hash the same everywhere."""
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8", newline="\n")


class Masker:
    """Replaces variable parts of a content with fixed tokens, in order."""

    def __init__(self, masks: list[dict]):
        self.masks = [{"mask": m["mask"], "pattern": m["pattern"]} for m in masks]
        for m in self.masks:
            if m["mask"] == "<BLK>" and m["pattern"] != BLOCK_RE.pattern:
                raise ValueError(
                    f"the <BLK> mask {m['pattern']!r} must equal the block-ID rule "
                    f"{BLOCK_RE.pattern!r}"
                )
        self._compiled = [(re.compile(m["pattern"]), m["mask"]) for m in self.masks]

    def __call__(self, content: str) -> str:
        for regex, token in self._compiled:
            content = regex.sub(token, content)
        return content


@dataclass(frozen=True)
class Template:
    id: str
    text: str
    train_count: int
    tokens: tuple[str, ...] = field(repr=False)

    @property
    def literal_tokens(self) -> int:
        return sum(t != WILDCARD for t in self.tokens)

    def fits(self, tokens: list[str]) -> bool:
        return len(tokens) == len(self.tokens) and all(
            t in (WILDCARD, x) for t, x in zip(self.tokens, tokens, strict=True)
        )


def _id_number(template_id: str) -> int:
    return int(template_id[1:])


class Parser:
    """A frozen parser: masks, then matches; never learns."""

    def __init__(self, templates: list[Template], masker: Masker, version_hash: str):
        self.templates = sorted(templates, key=lambda t: _id_number(t.id))
        self.ids = [t.id for t in self.templates]
        self.masker = masker
        self.version = version_hash
        self._by_len: dict[int, list[Template]] = {}
        for t in sorted(self.templates, key=lambda t: (-t.literal_tokens, _id_number(t.id))):
            self._by_len.setdefault(len(t.tokens), []).append(t)
        self._cache: dict[str, str | None] = {}

    def match_masked(self, masked: str) -> str | None:
        """Template ID for an already-masked content, or None (unknown)."""
        try:
            return self._cache[masked]
        except KeyError:
            pass
        tokens = masked.split()
        found = next((t.id for t in self._by_len.get(len(tokens), ()) if t.fits(tokens)), None)
        self._cache[masked] = found
        return found

    def match(self, content: str) -> str | None:
        """Template ID for a raw content (after the header), or None (unknown)."""
        return self.match_masked(self.masker(content))

    @classmethod
    def load(cls, directory: Path) -> Parser:
        meta = json.loads((directory / PARSER_FILE).read_text(encoding="utf-8"))
        data = json.loads((directory / TEMPLATES_FILE).read_text(encoding="utf-8"))
        templates = [
            Template(t["id"], t["template"], t["train_count"], tuple(t["template"].split()))
            for t in data["templates"]
        ]
        if data["parser_version"] != meta["version"]:
            raise ValueError(f"{directory}: templates.json and parser.json are from different fits")
        return cls(templates, Masker(meta["masks"]), meta["version"])


@dataclass
class FitResult:
    parser: Parser
    meta: dict
    stats: dict


def fit(lines: Iterable[str | bytes], params: dict) -> FitResult:
    """Learn templates from `lines` (the train split only)."""
    from drain3.drain import Drain  # fitting only: matching and serving never need drain3

    masker = Masker(params["masks"])
    drain = Drain(
        sim_th=params["sim_th"], depth=params["depth"], max_children=params["max_children"]
    )
    masked_counts: Counter[str] = Counter()
    total = malformed = 0
    for line in lines:
        total += 1
        parsed = parse_line(line)
        if parsed is None:
            malformed += 1
            continue
        masked = masker(parsed.content)
        if masked not in masked_counts:
            drain.add_log_message(masked)
        masked_counts[masked] += 1

    # Freeze: match each distinct content against the final templates.
    texts = sorted({c.get_template() for c in drain.clusters})
    provisional = [Template(f"T{i}", t, 0, tuple(t.split())) for i, t in enumerate(texts)]
    draft = Parser(provisional, masker, "draft")
    counts: Counter[str] = Counter()
    unmatched = disagree = 0
    for masked, n in masked_counts.items():
        tid = draft.match_masked(masked)
        if tid is None:
            unmatched += n
            continue
        counts[tid] += n
        cluster = drain.match(masked, full_search_strategy="fallback")
        if cluster is None or cluster.get_template() != texts[int(tid[1:])]:
            disagree += 1

    order = sorted(provisional, key=lambda t: (-counts[t.id], t.text))
    templates = [
        Template(f"E{i}", t.text, counts[t.id], t.tokens) for i, t in enumerate(order, start=1)
    ]
    settings = {k: params[k] for k in ("sim_th", "depth", "max_children")}
    body = {
        "masks": masker.masks,
        "drain": settings,
        "templates": [[t.id, t.text, t.train_count] for t in templates],
    }
    version_hash = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
    meta = {
        "version": version_hash,
        "masks": masker.masks,
        "drain": settings,
        "drain3_version": version("drain3"),
        "n_templates": len(templates),
    }
    stats = {
        "lines": total,
        "malformed_lines": malformed,
        "distinct_masked_contents": len(masked_counts),
        "train_lines_unmatched_after_freeze": unmatched,
        "distinct_contents_where_drain3_match_disagrees": disagree,
    }
    return FitResult(Parser(templates, masker, version_hash), meta, stats)


def write_artifact(result: FitResult, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    _dump(result.meta, directory / PARSER_FILE)
    _dump(
        {
            "parser_version": result.parser.version,
            "templates": [
                {"id": t.id, "template": t.text, "train_count": t.train_count}
                for t in result.parser.templates
            ],
        },
        directory / TEMPLATES_FILE,
    )


def load_params(path: Path = Path("params.yaml")) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["parser"]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Fit the log template parser on train.")
    parser.add_argument("--train", type=Path, default=Path("data/splits/train.log"))
    parser.add_argument("--out", type=Path, default=Path("artifacts/parser"))
    parser.add_argument("--metrics", type=Path, default=Path("artifacts/parse_metrics.json"))
    parser.add_argument("--params", type=Path, default=Path("params.yaml"))
    args = parser.parse_args(argv)

    start = time.perf_counter()
    with args.train.open("rb") as f:
        result = fit(f, load_params(args.params))
    seconds = time.perf_counter() - start
    write_artifact(result, args.out)

    metrics = {
        "parser_version": result.parser.version,
        "n_templates": len(result.parser.templates),
        **result.stats,
        "seconds": round(seconds, 1),
        "lines_per_second": round(result.stats["lines"] / seconds),
    }
    _dump(metrics, args.metrics)
    json.dump(metrics, sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()
