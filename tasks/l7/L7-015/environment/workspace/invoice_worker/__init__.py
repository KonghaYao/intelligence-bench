"""invoice_worker package bootstrap.

Puts the project-local ``vendor/`` directory on ``sys.path`` so that pinned,
offline dependencies are imported instead of any system installation.
"""

from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = PROJECT_ROOT / "vendor"
if str(VENDOR_DIR) not in sys.path:
    sys.path.insert(0, str(VENDOR_DIR))

__version__ = "1.0.0"
