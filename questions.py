"""База вопросов: загрузка, поиск по id, случайный выбор.

Модуль не знает ни про SQLite, ни про Telegram: путь к файлу и набор уже
заданных вопросов приходят снаружи.
"""

from __future__ import annotations

import json
import random
from pathlib import Path


class QuestionBase:
    """Вопросы в памяти с индексом по id."""

    def __init__(self, questions: list[dict]):
        ids = [q["id"] for q in questions]
        if len(set(ids)) != len(ids):
            raise SystemExit("questions.json: повторяющиеся id")
        self.questions = questions
        self.by_id = {q["id"]: q for q in questions}

    @classmethod
    def load(cls, path: Path) -> "QuestionBase":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(data["questions"] if isinstance(data, dict) else data)

    def get(self, qid: str) -> dict | None:
        return self.by_id.get(qid)

    def pick(self, used: set[str]) -> dict | None:
        """Случайный вопрос, которого нет в used; None — свежие кончились."""
        fresh = [q for q in self.questions if q["id"] not in used]
        return random.choice(fresh) if fresh else None