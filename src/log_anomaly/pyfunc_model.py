"""The model definition MLflow loads ("models from code").

Saved with every logged model and executed at load time, instead of a
cloudpickled object. It only names the class; the class itself lives in
`log_anomaly.serving_model`, bundled with the model through `code_paths`.
"""

from mlflow.models import set_model

from log_anomaly.serving_model import LogAnomalyModel

set_model(LogAnomalyModel())
