"""A second process of the API, for test_two_processes.py: same database, same Redis, a disk of its
own. Runs the Python it is given on its input, one JSON string a line, and answers `result`."""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "application" / "api"), str(ROOT / "application" / "utils")]
answers = os.fdopen(os.dup(1), "w")
os.dup2(2, 1)  # what the API prints is not an answer

import modelData  # noqa: E402

modelData.compute_embedding = lambda text: [0.1] * 384
modelData.compute_embeddings = lambda texts: [[0.1] * 384 for _ in texts]

import app  # noqa: E402
import connectors.csv_file  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

disk = Path(os.environ["PEER_DISK"])
connectors.csv_file.UPLOADS_DIR = str(disk / "uploads")
modelData.dvc_push = lambda *a, **k: None
modelData._log_training_run_to_mlflow = lambda **k: None
space: dict = {"app": app, "http": TestClient(app.app), "disk": disk}

print(json.dumps({"ready": True}), file=answers, flush=True)
for line in sys.stdin:
    try:
        exec(compile(json.loads(line), "<test>", "exec"), space)
        answer = {"result": space.pop("result", None)}
    except BaseException as error:  # noqa: BLE001 - told to the test
        import traceback
        answer = {"error": f"{type(error).__name__}: {error}\n{traceback.format_exc()}"}
    print(json.dumps(answer), file=answers, flush=True)
