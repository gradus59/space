"""Space configuration: where the user's data lives and the secrets it needs.

Code and data both live in this repository, but apart: code in data/, user data in space-data/
(gitignored, never in git). The code can be rewritten, the data must be kept.
Secrets live in space-data/.env.
"""
from __future__ import annotations

import os
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]          # E:/projects/space
SPACE_DATA = Path(os.environ.get("SPACE_DATA") or REPO / "space-data")


def load_env(path: Path = SPACE_DATA / ".env") -> None:
    """Minimal KEY=VALUE reader. Real environment variables take precedence."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def secret(name: str) -> str | None:
    return os.environ.get(name) or None


def data_dir(*parts: str) -> Path:
    path = SPACE_DATA.joinpath(*parts)
    path.mkdir(parents=True, exist_ok=True)
    return path


load_env()

# После load_env: переменные из space-data/.env тоже действуют (SPACE_HOST, SPACE_PORT)
HOST = os.environ.get("SPACE_HOST", "127.0.0.1")
PORT = int(os.environ.get("SPACE_PORT", "8800"))

# Раздел «Инструменты»: где живёт репозиторий коннектора. Переезд — поменяй в space-data/.env
# (SPACE_CONNECTOR=E:/...) или в переменной окружения, код не трогаем.
CONNECTOR_REPO = Path(os.environ.get("SPACE_CONNECTOR") or r"E:\projects\connector-v2")
