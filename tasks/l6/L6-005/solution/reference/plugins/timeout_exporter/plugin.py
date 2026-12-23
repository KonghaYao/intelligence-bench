import json
import sys
import time


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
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
        elif msg_type == "export":
            time.sleep(float(config.get("sleep_seconds", 30.0)))
            send({"type": "ack", "id": (message.get("message") or {}).get("id")})
        elif msg_type == "shutdown":
            break
        elif msg_type == "ping":
            send({"type": "pong"})


if __name__ == "__main__":
    main()
