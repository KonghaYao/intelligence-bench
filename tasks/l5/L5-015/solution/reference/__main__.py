try:
    from .scheduler import main
except ImportError:
    from scheduler import main


if __name__ == "__main__":
    raise SystemExit(main())
