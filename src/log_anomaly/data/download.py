"""Download Loghub HDFS_v1 from Zenodo and verify it against pinned checksums.

    python -m log_anomaly.data.download                   download, verify, extract
    python -m log_anomaly.data.download --write-manifest  (re)pin the checksums

A normal run trusts only config/dataset-manifest.json: any file that doesn't
match it is refused. --write-manifest checks the archive against the md5 and
size Zenodo publishes, then records SHA-256s, sizes and the log's line count.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml

CHUNK = 1024 * 1024
USER_AGENT = "log-anomaly-downloader"


class ChecksumError(Exception):
    """A file doesn't match its pinned checksum, size or line count."""


@dataclass
class FileStats:
    size: int
    md5: str
    sha256: str
    lines: int


def file_stats(path: Path) -> FileStats:
    """Size, md5, SHA-256 and newline count of a file, in one streaming pass."""
    md5, sha256 = hashlib.md5(usedforsecurity=False), hashlib.sha256()
    size = lines = 0
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            md5.update(chunk)
            sha256.update(chunk)
            size += len(chunk)
            lines += chunk.count(b"\n")
    return FileStats(size, md5.hexdigest(), sha256.hexdigest(), lines)


def verify_file(path: Path, expected: dict) -> FileStats:
    """Raise ChecksumError unless the file matches every value in `expected`.

    `expected` may hold size, sha256, md5 and lines; missing keys aren't checked.
    """
    if not path.is_file():
        raise ChecksumError(f"{path}: missing")
    stats = file_stats(path)
    for key in ("size", "sha256", "md5", "lines"):
        if key in expected and getattr(stats, key) != expected[key]:
            raise ChecksumError(f"{path}: {key} is {getattr(stats, key)}, expected {expected[key]}")
    return stats


def load_config(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def raw_name(member: str) -> str:
    """data/raw file name for an archive member: its base name."""
    return PurePosixPath(member).name


def download(url: str, dest: Path) -> None:
    """Stream `url` to `dest`, printing progress; written via a .part file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp, part.open("wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done, next_report = 0, 0
        while chunk := resp.read(CHUNK):
            out.write(chunk)
            done += len(chunk)
            pct = done * 100 // total if total else 0
            if pct >= next_report:
                print(f"  {done / 1e6:7.1f} MB  {pct:3d}%", file=sys.stderr, flush=True)
                next_report = pct + 10
    part.replace(dest)


def extract(zip_path: Path, members: list[str], raw_dir: Path) -> None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        for member in members:
            if member not in names:
                raise SystemExit(
                    f"{member} is not in {zip_path.name}. Its contents:\n  " + "\n  ".join(names)
                )
            target = raw_dir / raw_name(member)
            with zf.open(member) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst, CHUNK)
            print(f"extracted {member} -> {target}")


def zenodo_published(api_url: str, file_name: str) -> dict:
    req = urllib.request.Request(api_url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp:
        record = json.load(resp)
    for f in record["files"]:
        if f["key"] == file_name:
            algo, _, value = f["checksum"].partition(":")
            if algo != "md5":
                raise SystemExit(f"unexpected checksum type from Zenodo: {f['checksum']}")
            return {"size": f["size"], "md5": value}
    raise SystemExit(f"{file_name} not found in Zenodo record {api_url}")


def write_manifest(cfg: dict) -> None:
    src, paths = cfg["source"], cfg["paths"]
    zip_path = Path(paths["download_dir"]) / src["file_name"]
    raw_dir = Path(paths["raw_dir"])

    published = zenodo_published(src["api_url"], src["file_name"])
    print(f"Zenodo publishes {src['file_name']}: {published['size']} bytes, md5 {published['md5']}")
    try:
        zip_stats = verify_file(zip_path, published)
        print(f"{zip_path} already downloaded and matches Zenodo")
    except ChecksumError as e:
        print(f"{e}; downloading")
        download(src["url"], zip_path)
        zip_stats = verify_file(zip_path, published)

    with zipfile.ZipFile(zip_path) as zf:
        print(f"{zip_path.name} contains:")
        for info in zf.infolist():
            print(f"  {info.file_size:>14,}  {info.filename}")
    extract(zip_path, cfg["keep"], raw_dir)

    files = {}
    for member in cfg["keep"]:
        name = raw_name(member)
        stats = file_stats(raw_dir / name)
        expected_lines = cfg.get("expected_lines", {}).get(name)
        if expected_lines is not None and stats.lines != expected_lines:
            raise ChecksumError(f"{name}: {stats.lines} lines, expected {expected_lines}")
        files[name] = {
            "member": member,
            "size": stats.size,
            "sha256": stats.sha256,
            "lines": stats.lines,
        }

    manifest = {
        "source": {"zenodo_record": src["zenodo_record"], "url": src["url"]},
        "archive": {
            "file_name": src["file_name"],
            "size": zip_stats.size,
            "md5": zip_stats.md5,
            "sha256": zip_stats.sha256,
        },
        "files": files,
    }
    Path(paths["manifest"]).write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"wrote {paths['manifest']}")


def fetch(cfg: dict) -> None:
    """Make data/raw match the manifest, downloading only what's needed."""
    paths = cfg["paths"]
    manifest_path = Path(paths["manifest"])
    if not manifest_path.is_file():
        raise SystemExit(f"{manifest_path} is missing; run with --write-manifest first")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    archive, files = manifest["archive"], manifest["files"]
    raw_dir = Path(paths["raw_dir"])

    def raw_valid() -> bool:
        try:
            for name, expected in files.items():
                verify_file(raw_dir / name, expected)
        except ChecksumError as e:
            print(e)
            return False
        return True

    if raw_valid():
        print(f"{raw_dir}: all files present and valid; nothing to do")
        return

    zip_path = Path(paths["download_dir"]) / archive["file_name"]
    expected_zip = {k: archive[k] for k in ("size", "md5", "sha256")}
    try:
        verify_file(zip_path, expected_zip)
        print(f"{zip_path}: present and valid")
    except ChecksumError as e:
        print(f"{e}; downloading {manifest['source']['url']}")
        download(manifest["source"]["url"], zip_path)
        try:
            verify_file(zip_path, expected_zip)
        except ChecksumError as bad:
            zip_path.unlink()
            raise SystemExit(f"refused: {bad}") from bad
        print(f"{zip_path}: md5 and SHA-256 match the manifest")

    extract(zip_path, [f["member"] for f in files.values()], raw_dir)
    for name, expected in files.items():
        try:
            verify_file(raw_dir / name, expected)
        except ChecksumError as bad:
            raise SystemExit(f"refused: {bad}") from bad
    print(f"{raw_dir}: all files verified against {manifest_path}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=Path("config/dataset.yaml"))
    parser.add_argument(
        "--write-manifest",
        action="store_true",
        help="check the archive against Zenodo, then (re)write the pinned checksums",
    )
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    if args.write_manifest:
        write_manifest(cfg)
    else:
        fetch(cfg)


if __name__ == "__main__":
    main()
