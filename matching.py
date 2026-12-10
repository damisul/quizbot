"""Сверка ответа игрока с ответом и алиасами вопроса.

Чистые функции: ни базы, ни сети, ни настроек — порог схожести приходит
параметром, поэтому модуль тестируется сам по себе.
"""

from __future__ import annotations

import difflib
import re

_PUNCT = re.compile(r"[^\w\s]+", re.UNICODE)
_WS = re.compile(r"\s+")


def normalize(text: str) -> str:
    """Нижний регистр, ё→е, без пунктуации и лишних пробелов."""
    text = text.casefold().replace("ё", "е")
    text = _PUNCT.sub(" ", text)
    return _WS.sub(" ", text).strip()


def _tokens(text: str) -> list[str]:
    return normalize(text).split()


def _token_match(a: str, b: str) -> bool:
    """Совпадение с поправкой на русскую морфологию: шоколадная/шоколадной."""
    if a == b:
        return True
    if min(len(a), len(b)) >= 4 and a[:4] == b[:4]:
        return True
    return False


def _covers(guess: list[str], want: list[str]) -> bool:
    """Все слова ответа присутствуют в догадке (лишние слова допускаются)."""
    pool = list(guess)
    for word in want:
        hit = next((i for i, g in enumerate(pool) if _token_match(g, word)), None)
        if hit is None:
            return False
        pool.pop(hit)
    return True


_FILLERS = {"это", "ответ", "наверное", "кажется", "думаю", "этот", "эта", "был", "была"}


def is_correct(answer_text: str, question: dict, fuzzy: float = 0.88) -> bool:
    """Считается ли ответ верным: по словам, подстрокой или с опечаткой."""
    got = normalize(answer_text)
    if not got:
        return False
    got_tokens = [t for t in got.split() if t not in _FILLERS]
    variants = [question["answer"]] + question.get("aliases", [])
    for variant in variants:
        want = normalize(variant)
        if not want:
            continue
        want_tokens = want.split()
        if _covers(got_tokens, want_tokens) and len(got_tokens) <= len(want_tokens) + 4:
            return True
        if len(want) >= 4 and re.search(rf"(^|\s){re.escape(want)}($|\s)", got):
            return True
        if difflib.SequenceMatcher(None, got, want).ratio() >= fuzzy:
            return True
        # опечатка/лишние вводные слова: сравниваем хвост фразы
        for i in range(1, min(4, len(got_tokens))):
            if difflib.SequenceMatcher(None, " ".join(got_tokens[i:]), want).ratio() >= fuzzy:
                return True
    return False