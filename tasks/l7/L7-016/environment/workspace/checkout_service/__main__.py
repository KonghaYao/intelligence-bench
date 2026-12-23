"""Entrypoint for ``python -m checkout_service``."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
