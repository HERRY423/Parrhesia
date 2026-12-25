"""Checkout-safe launcher for the built-in Parrhesia isolated reviewer/adjudicator adapter."""
from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from parrhesia.isolated_adapter import run_isolated_adapter

if __name__ == "__main__":
    raise SystemExit(run_isolated_adapter())
