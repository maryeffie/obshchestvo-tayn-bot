"""Корень репозитория в sys.path, чтобы `pytest` видел пакет `bot` и пакет `tests`."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
