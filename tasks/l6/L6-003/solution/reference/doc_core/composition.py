from doc_core.adapters.factory import make_storage
from doc_core.adapters.system import SystemClock, UuidGenerator
from doc_core.config import load_config
from doc_core.engine.engine import DocEngine
from doc_core.log.service import OperationLog
from doc_core.sync.batch import BatchService
from pathlib import Path


class Runtime:
    def __init__(self, storage, log, engine, batches, config):
        self.storage = storage
        self.log = log
        self.engine = engine
        self.batches = batches
        self.config = config


def build_runtime(config_path=None, backend=None, data_dir=None):
    config = load_config(config_path)
    if backend:
        config["backend"] = str(backend).lower()
    if data_dir:
        config["data_dir"] = str(Path(data_dir).expanduser().resolve())
    storage = make_storage(config["backend"], config["data_dir"])
    log = OperationLog()
    engine = DocEngine(storage, log, SystemClock(), UuidGenerator())
    batches = BatchService(storage, log)
    return Runtime(storage, log, engine, batches, config)
