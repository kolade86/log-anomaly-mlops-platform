# Stage 1: HDFS data, DVC and the time-based split (10 Dec 2026)

## What was proved

1. **The raw data is the published data.** The archive was downloaded from
   Zenodo record 8196385 and matched the md5 and size Zenodo publishes. Its
   SHA-256, and the SHA-256, size and line count of the two files we keep
   (`HDFS.log`, 11,175,629 lines, and `anomaly_label.csv`), are pinned in
   `config/dataset-manifest.json`. A normal run refuses any file that doesn't
   match, and does nothing when everything is already valid.
2. **The data is versioned.** `data/raw` is tracked by DVC, and the split is a
   DVC stage (`dvc.yaml`, `dvc.lock`). Both are stored in a local SeaweedFS
   object store (S3 API on 127.0.0.1:8333 only).
3. **`dvc pull` brings back byte-identical data.** After `dvc push`, the local
   data and DVC cache were deleted with `scripts/clean_local.sh`. `dvc pull`
   restored them, and all 7 files had the same SHA-256 as before
   (`checksums-before.txt`, `checksums-after.txt`). `dvc status` was clean.
4. **The split is deterministic.** It was run twice. The three logs and
   `blocks.csv` had the same SHA-256 both times. Only `summary.json` changed,
   because it is now written with LF endings on every OS, so its hash doesn't
   depend on where the stage runs.

## The split

Blocks are ordered by when they first appear in the log and cut 60 / 25 / 15.
Every line goes with its block, so no block is split across parts.

| Split | Lines | Blocks | Anomalous blocks | Anomaly rate | Blocks first seen |
|---|---:|---:|---:|---:|---|
| train | 7,286,422 | 345,036 | 11,158 | 3.23% | 2008-11-09 20:35:18 to 2008-11-11 04:17:26 |
| held-out | 2,540,827 | 143,765 | 4,564 | 3.17% | 2008-11-11 04:17:26 to 08:33:10 |
| CT | 1,348,380 | 86,260 | 1,116 | 1.29% | 2008-11-11 08:33:10 to 11:04:13 |
| **total** | **11,175,629** | **575,061** | **16,838** | 2.93% | |

- No lines were dropped: every line has a block ID and a timestamp.
- Every block has a label, and every labelled block appears in the log.
- Neighbouring splits share a boundary second: blocks first seen in the same
  second are ordered by block ID.
- The CT slice has a lower anomaly rate (1.3%) than train and held-out (about
  3.2%). That comes from the data, not the method, and is worth keeping in
  mind when the CT retrain is compared with the champion.

Full numbers: `summary.json`. Commands and trimmed output: `commands.txt`.

## Disk use

| What | Size |
|---|---:|
| `data/raw` | 1.5 GB |
| `data/splits` | 1.6 GB |
| `.dvc/cache` (a second copy of both) | 3.0 GB |
| `data/download/HDFS_v1.zip` | 178 MB |
| Docker volume `log-anomaly_objectstore-data` | 379.5 MB |
| Docker image `chrislusf/seaweedfs:4.57` | 819 MB |
