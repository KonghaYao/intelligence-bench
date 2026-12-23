import json
import sys


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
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
        elif msg_type == "process":
            send({"type": "result", "message": message.get("message")})
        elif msg_type == "shutdown":
            break
        elif msg_type == "ping":
            send({"type": "pong"})


if __name__ == "__main__":
    main()
