"""Compatibility shim delegating ``python3 -m crapper`` to ``tools/metrics/crap.py``."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

_PACK_DIR = str(Path(__file__).resolve().parents[3])
if _PACK_DIR not in sys.path:
    sys.path.insert(0, _PACK_DIR)

_crap = importlib.import_module("tools.metrics.crap")
HELP = _crap.HELP
main = _crap.main
parse_args = _crap.parse_args
run = _crap.run

__all__ = ["HELP", "main", "parse_args", "run"]
