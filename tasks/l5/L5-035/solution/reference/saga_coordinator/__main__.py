from . import execute_saga


def main() -> None:
    # The library is intended to be invoked programmatically. This entry point
    # keeps `python -m saga_coordinator` runnable without requiring network or
    # third-party packages.
    print("saga_coordinator ready; import execute_saga from saga_coordinator")


if __name__ == "__main__":
    main()
