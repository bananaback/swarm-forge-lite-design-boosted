"""Compatibility shim delegating ``python3 -m dryer`` to ``tools/metrics/dry.py``."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

_PACK_DIR = str(Path(__file__).resolve().parents[3])
if _PACK_DIR not in sys.path:
    sys.path.insert(0, _PACK_DIR)

_dry = importlib.import_module("tools.metrics.dry")
HELP = _dry.HELP
main = _dry.main
parse_args = _dry.parse_args
run = _dry.run

__all__ = ["HELP", "main", "parse_args", "run"]
