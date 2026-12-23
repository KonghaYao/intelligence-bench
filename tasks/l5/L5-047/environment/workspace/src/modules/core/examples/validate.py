import sys


def main():
    print("validation failed: missing field 'name'", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
