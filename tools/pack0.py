"""Пак 0: сборка packs/0.json из questions.json с решениями tools/pack_review.json.

Основная база больше не встраивается в бота — это обычный пак с номером 0.
Скрипт применяет к исходнику те же решения ревью, что и импортёр паков:
`drop` убирает вопрос, `aliases` добавляет синонимы.
"""

from __future__ import annotations

import argparse
import json
import re
import unicodedata
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
SRC = BASE / "questions.json"
REVIEW = BASE / "tools" / "pack_review.json"
OUT = BASE / "packs" / "0.json"

PACK = {
    "id": 0,
    "title": "Основная база",
    "truedl": None,
    "difficulty": "—",
    "editors": [],
    "license": "см. вопросы (db.chgk.info)",
}


def clean_answer(value: str) -> str:
    """Снять артефакты выгрузки: combining-ударения и заглавную «ударную» букву."""
    value = value.replace("\u0301", "")
    value = unicodedata.normalize("NFC", value)
    words = []
    for word in value.split(" "):
        if re.search(r"[а-яё][А-ЯЁ][а-яё]", word) or (
                len(word) > 2 and word[:2].isupper() and word[2:].islower()):
            word = word.lower().capitalize()
        words.append(word)
    return " ".join(words)


def norm(value: str) -> str:
    return value.strip().lower()


def merge_aliases(answer: str, aliases: list[str]) -> list[str]:
    out, seen = [], {norm(answer)}
    for alias in aliases:
        alias = clean_answer(str(alias)).strip()
        if alias and norm(alias) not in seen:
            seen.add(norm(alias))
            out.append(alias)
    return out


def build(src: Path = SRC, review_path: Path = REVIEW, out: Path = OUT) -> dict:
    data = json.loads(src.read_text(encoding="utf-8"))
    review = json.loads(review_path.read_text(encoding="utf-8"))
    questions, dropped = [], 0
    for q in data["questions"]:
        note = review.get(q["id"]) or {}
        if note.get("drop"):
            dropped += 1
            continue
        answer = clean_answer(str(q["answer"]))
        item = dict(q)
        item["answer"] = answer
        item["aliases"] = merge_aliases(answer, list(q.get("aliases") or []) + list(note.get("aliases") or []))
        questions.append(item)

    pack = {"pack": dict(PACK, source=data.get("source", "")), "questions": questions}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"questions": len(questions), "dropped": dropped, "out": str(out)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Собрать пак 0 из questions.json")
    parser.add_argument("--out", default=str(OUT))
    args = parser.parse_args()
    res = build(out=Path(args.out))
    print(f"пак 0: {res['questions']} вопросов, отброшено ревью {res['dropped']} → {res['out']}")


if __name__ == "__main__":
    main()
