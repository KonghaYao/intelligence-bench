import json
import os
import tempfile


class EvolvePlannerError(Exception):
    pass


class RequestError(EvolvePlannerError):
    pass


class DependencyCycleError(EvolvePlannerError):
    pass


class InfeasibleError(EvolvePlannerError):
    pass


class PlanValidationError(EvolvePlannerError):
    pass


class SimulationError(EvolvePlannerError):
    pass


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def read_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _serialize_json(data):
    return (
        json.dumps(
            data,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    )


def _prepare_temp(path, data):
    target = os.path.abspath(os.fspath(path))
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        prefix="." + os.path.basename(target) + ".",
        suffix=".tmp",
        dir=parent,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(_serialize_json(data))
            handle.flush()
            os.fsync(handle.fileno())
        return temp_path, target
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def atomic_write_json(path, data):
    temp_path, target = _prepare_temp(path, data)
    try:
        os.replace(temp_path, target)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def atomic_write_json_many(entries):
    prepared = []
    try:
        for path, data in entries:
            prepared.append(_prepare_temp(path, data))
        for temp_path, target in prepared:
            os.replace(temp_path, target)
    except BaseException:
        for temp_path, _target in prepared:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        raise
