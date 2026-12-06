"""Entry point for the APC Smart Control desktop application."""
from pathlib import Path
import sys

PROJECT_SRC = Path(__file__).resolve().parent / "src"
sys.path.insert(0, str(PROJECT_SRC))

from apc_smart.app import main


if __name__ == "__main__":
    raise SystemExit(main())
