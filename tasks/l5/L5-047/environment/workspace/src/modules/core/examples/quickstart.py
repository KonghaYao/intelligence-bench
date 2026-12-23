import json


def main():
    payload = {"name": "demo", "values": [1, 2, 3]}
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
