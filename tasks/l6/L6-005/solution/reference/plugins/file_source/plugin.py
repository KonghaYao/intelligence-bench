import json
import sys


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def normalise_record(value, index):
    if isinstance(value, dict):
        record = dict(value)
    else:
        record = {"value": value}
    item_id = record.get("id")
    if item_id is None:
        item_id = "line-%d" % (index + 1)
    record["id"] = item_id
    return {"id": str(item_id), "payload": record}


def load_records(path):
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    stripped = text.strip()
    if not stripped:
        return []
    try:
        data = json.loads(stripped)
        if isinstance(data, list):
            values = data
        elif isinstance(data, dict) and isinstance(data.get("records"), list):
            values = data["records"]
        else:
            values = [data]
        return [normalise_record(value, index) for index, value in enumerate(values)]
    except Exception:
        pass
    records = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except Exception:
            value = {"text": line}
        records.append(normalise_record(value, len(records)))
    return records


def main():
    config = {}
    records = []
    index = 0
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except Exception:
            continue
        msg_type = message.get("type")
        if msg_type == "init":
            config = message.get("config") or {}
            try:
                records = load_records(config.get("path"))
            except Exception as exc:
                send({"type": "error", "fatal": True, "error": "cannot read source: %s" % exc})
                break
            send({"type": "ready"})
        elif msg_type == "next":
            if index >= len(records):
                send({"type": "end"})
            else:
                send({"type": "message", "message": records[index]})
                index += 1
        elif msg_type == "shutdown":
            break
        elif msg_type == "ping":
            send({"type": "pong"})


if __name__ == "__main__":
    main()
