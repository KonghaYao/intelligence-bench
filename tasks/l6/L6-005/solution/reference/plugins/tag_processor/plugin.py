import json
import sys


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main():
    config = {}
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
            send({"type": "ready"})
        elif msg_type == "process":
            incoming = message.get("message") or {}
            payload = incoming.get("payload")
            if not isinstance(payload, dict):
                payload = {"value": payload}
            else:
                payload = dict(payload)
            merge = config.get("merge")
            if isinstance(merge, dict):
                payload.update(merge)
            if "key" in config:
                payload[str(config.get("key"))] = config.get("value")
            send({"type": "result", "message": {"id": incoming.get("id"), "payload": payload}})
        elif msg_type == "shutdown":
            break
        elif msg_type == "ping":
            send({"type": "pong"})


if __name__ == "__main__":
    main()
