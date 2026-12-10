"""The monitor: data quality, drift and live model quality from the prediction capture.

Runs as its own service (`python -m log_anomaly.monitoring`) with its own
dependencies (requirements-monitor.txt: Evidently needs pandas 2, so the monitor
image doesn't install the package's pandas 3 core). It never runs scoring code:
it reads capture records, the training features of the served version and the
labels.

The two traffic sources are kept strictly apart:

- `hdfs_replay` is labelled, so it measures the model: drift and live quality
  use only these records;
- `k8s_live` is unlabelled, so it measures only the integration: volume and
  the unknown-line rate, never drift or quality.
"""

MODEL_SOURCE = "hdfs_replay"  # the only source that measures the model
SOURCES = ("hdfs_replay", "k8s_live")
