# Stage 2: Drain3 parser and template-count features (10 Dec 2026)

## What was proved

1. **Templates are learned from train only, then frozen.** Drain3 found
   **44 templates** in the 7,286,422 train lines (159 distinct contents after
   masking block IDs, IPs and numbers). The frozen parser (`templates.json`,
   `parser.json`; version `3a9ebcec2e195f80`) matches every train line, and
   agrees with Drain3's own `match()` on all 159 contents. Matching never adds
   a template: a line that fits none is counted as `unknown`.
2. **One feature function for batch and online.** Each block becomes one row:
   a count per template E1..E44 in fixed order, `unknown` and `n_lines`. A test
   checks that featurizing a whole file equals featurizing each block's lines
   on their own. The label is attached separately, for evaluation only.
3. **The features agree with stage 1.** Rows, anomalous blocks and lines per
   split equal the stage 1 split summary (the stage fails otherwise).
4. **Deterministic.** `dvc repro --force` of `parse` and `features` gave
   byte-identical `templates.json`, `parser.json`, the three Parquet files and
   `features_summary.json` (`sha256-run1.txt`, `sha256-run2.txt`).

## Templates

The 10 most frequent in train, out of 44 (all of them: `templates.json`):

| ID | Train lines | Template |
|---|---:|---|
| E1 | 1,033,272 | `Receiving block <BLK> src: /<IP> dest: /<IP>` |
| E2 | 1,031,080 | `BLOCK* NameSystem.addStoredBlock: blockMap updated: <IP> is added to <BLK> size <NUM>` |
| E3 | 1,022,438 | `PacketResponder <NUM> for block <BLK> <*>` |
| E4 | 1,022,339 | `Received block <BLK> of size <NUM> from /<IP>` |
| E5 | 957,358 | `Deleting block <BLK> file <*>` |
| E6 | 953,448 | `BLOCK* NameSystem.delete: <BLK> is added to invalidSet of <IP>` |
| E7 | 426,284 | `<IP> Served block <BLK> to /<IP>` |
| E8 | 356,207 | `<IP>:Got exception while serving <BLK> to /<IP>:` |
| E9 | 345,036 | `BLOCK* NameSystem.allocateBlock: <*> <BLK>` |
| E10 | 113,166 | `Verification succeeded for <BLK>` |

## Unknown lines per split

| Split | Rows (blocks) | Lines | Unknown lines | Unknown rate |
|---|---:|---:|---:|---:|
| train | 345,036 | 7,286,422 | 0 | 0 |
| held-out | 143,765 | 2,540,827 | 15 | 0.0006% |
| CT | 86,260 | 1,348,380 | 0 | 0 |

The 15 held-out lines are three message forms that never occur in train:

- 10 × `Adding an already existing block <BLK>`, a WARN from `dfs.DataBlockScanner`;
- 3 × `Exception in receiveBlock for block <BLK> java.io.IOException: Broken pipe`.
  Train has this event only with a shorter exception text, and a template must
  have the same number of tokens as the line;
- 2 × `PacketResponder <BLK> <NUM> Exception java.io.IOException: The stream is closed`.

They fall in 10 blocks, and **all 10 are labelled anomalous**. This is what the
`unknown` count is for: new behaviour shows up as unknown lines instead of
being forced into a template.

## Sanity check: do the features carry signal?

The 5 templates whose mean count per block differs most between anomalous and
normal blocks in train (333,878 normal, 11,158 anomalous):

| ID | Template | Normal | Anomalous |
|---|---|---:|---:|
| E4 | `Received block <BLK> of size <NUM> from /<IP>` | 3.000 | 1.856 |
| E3 | `PacketResponder <NUM> for block <BLK> <*>` | 3.000 | 1.864 |
| E6 | `BLOCK* NameSystem.delete: <BLK> is added to invalidSet of <IP>` | 2.793 | 1.865 |
| E5 | `Deleting block <BLK> file <*>` | 2.797 | 2.092 |
| E2 | `BLOCK* NameSystem.addStoredBlock: blockMap updated: <IP> is added to <BLK> size <NUM>` | 3.009 | 2.378 |

A normal block is written to 3 DataNodes (the HDFS replication factor), so
each write event appears 3 times. Anomalous blocks complete fewer writes. This
only checks that the features carry signal; it isn't modelling.

## Time and size

| Stage | Time | Throughput | Output |
|---|---:|---:|---|
| parse (train only) | 50 s | 145,609 lines/s | `artifacts/parser/`: 7.7 KB |
| features (all splits) | 94 s | 118,637 lines/s | `data/features/`: 11 MB of Parquet (train 6.6 MB, held-out 2.8 MB, CT 1.7 MB) |

Masked contents repeat heavily (159 distinct in 7.3 million train lines), so
the parser caches template matches by masked content; the remaining time is
reading, header parsing and masking. The timings are in
`artifacts/parse_metrics.json` and `data/features/features_timing.json`, kept
apart from the deterministic outputs.

Commands and trimmed output: `commands.txt`. Pipeline graph: `dvc-dag.txt`.
