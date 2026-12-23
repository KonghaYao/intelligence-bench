"""Deterministic mock upstream for the model gateway project."""

import json
from pathlib import Path


def _load_models():
    candidates = [
        Path.cwd() / "data" / "models.json",
        Path(__file__).resolve().parent / "data" / "models.json",
    ]
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("models"), list):
            data = data["models"]
        if isinstance(data, list):
            return {
                model.get("id"): model
                for model in data
                if isinstance(model, dict) and isinstance(model.get("id"), str)
            }
    return {}


def call(model_id, request):
    model = _load_models().get(model_id)
    if isinstance(model, dict) and model.get("health") == "down":
        return {"ok": False, "output": None, "error": "model is down"}

    request_id = ""
    if isinstance(request, dict):
        request_id = request.get("request_id") or ""

    return {
        "ok": True,
        "output": "%s:%s:ok" % (model_id, request_id),
        "error": None,
    }
