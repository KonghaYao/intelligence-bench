import json
import os
import sys


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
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
            send({"type": "ready"})
        elif msg_type == "export":
            os._exit(23)
        elif msg_type == "shutdown":
            break
        elif msg_type == "ping":
            send({"type": "pong"})


if __name__ == "__main__":
    main()
