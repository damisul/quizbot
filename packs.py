"""Паки вопросов: файлы в каталоге, загрузка по требованию.

Пак — это JSON вида {"pack": {...}, "questions": [...]}; файл называется
`<id>.json`. Модуль не знает ни про Telegram, ни про SQLite.
"""

from __future__ import annotations

import json
from pathlib import Path

from questions import QuestionBase


def difficulty_label(truedl: float | None) -> str:
    """Метка сложности по TrueDL: ≤5 лёгкий, ≤7 средний, выше — сложный."""
    if truedl is None:
        return "—"
    if truedl <= 5.0:
        return "лёгкий"
    if truedl <= 7.0:
        return "средний"
    return "сложный"


class PackStore:
    """Паки в каталоге: один файл `<id>.json` на пак, чтение по требованию."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._bases: dict[int, QuestionBase] = {}

    def _files(self) -> list[Path]:
        return sorted(self.path.glob("*.json")) if self.path.is_dir() else []

    def list(self) -> list[dict]:
        """Метаданные паков: id, название, TrueDL, метка, число вопросов."""
        packs = []
        for file in self._files():
            try:
                data = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            pack = data.get("pack") or {}
            pack_id = pack.get("id")
            if pack_id is None and file.stem.isdigit():
                pack_id = int(file.stem)
            if pack_id is None:
                continue
            truedl = pack.get("truedl")
            packs.append({
                "id": int(pack_id),
                "title": pack.get("title") or file.stem,
                "truedl": truedl,
                "difficulty": pack.get("difficulty") or difficulty_label(truedl),
                "count": len(data.get("questions") or []),
            })
        return sorted(packs, key=lambda p: p["id"])

    def get(self, pack_id: int) -> QuestionBase | None:
        """База пака; None — файла нет или он битый."""
        pack_id = int(pack_id)
        if pack_id in self._bases:
            return self._bases[pack_id]
        file = self.path / f"{pack_id}.json"
        if not file.is_file():
            return None
        try:
            base = QuestionBase.load(file)
        except (OSError, ValueError, KeyError, SystemExit):
            return None
        self._bases[pack_id] = base
        return base

    def remaining(self, used: set[str]) -> dict[int, int]:
        """Сколько вопросов каждого пака ещё не задавалось."""
        counts = {}
        for pack in self.list():
            base = self.get(pack["id"])
            counts[pack["id"]] = (
                sum(1 for question in base.questions if question["id"] not in used)
                if base else 0
            )
        return counts