"""Pytest bootstrap: make the ``src`` layout importable without PYTHONPATH.

The project is a pure-stdlib ``src``-layout package run with
``PYTHONPATH=src`` (see README / RUNNING).  This root conftest keeps a bare
``python -m pytest`` invocation working in the provisioned virtualenv.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
