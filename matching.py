"""Сверка ответа игрока с ответом и алиасами вопроса.

Чистые функции: ни базы, ни сети, ни настроек — порог схожести приходит
параметром, поэтому модуль тестируется сам по себе.
"""

from __future__ import annotations

import difflib
import re
import unicodedata

_PUNCT = re.compile(r"[^\w\s]+", re.UNICODE)
_WS = re.compile(r"\s+")


def normalize(text: str) -> str:
    """Нижний регистр, ё→е, без ударений, пунктуации и лишних пробелов."""
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold().replace("ё", "е")
    text = _PUNCT.sub(" ", text)
    return _WS.sub(" ", text).strip()


def _tokens(text: str) -> list[str]:
    return normalize(text).split()


_CYR = re.compile(r"[а-яё]", re.IGNORECASE)

# Окончания, которыми различаются словоформы: гласные и ь/й. Согласную на конце не
# прощаем — иначе «стол» примет «стоп».
_ENDINGS = frozenset("аеёиоуыэюяйь")


def _token_match(a: str, b: str) -> bool:
    """Совпадение с поправкой на русскую морфологию: шоколадная/шоколадной."""
    if a == b:
        return True
    if not (_CYR.search(a) and _CYR.search(b)):
        return False
    # срез первых букв — правило для русских словоформ; на латинице он ловит
    # разные слова (черепаха/чёрная → cherepakha/chernaya), поэтому только кириллица
    if min(len(a), len(b)) >= 4 and a[:4] == b[:4]:
        return True
    # короткие слова: у четырёхбуквенного ответа основа — три буквы, и «пуль/пуля»
    # рушится как раз на четвёртой. Прощаем различие только в последней букве и
    # только когда оба варианта оканчиваются на гласную или ь/й (то есть на
    # окончание), а не на согласную — так «стоп» не станет «столом».
    return (
        min(len(a), len(b)) >= 4
        and a[:-1] == b[:-1]
        and a[-1] in _ENDINGS
        and b[-1] in _ENDINGS
    )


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

# предлог в начале ответа игрок часто опускает: «в Брюсселе» ≈ «Брюссель»
_PREPS = {"в", "во", "на", "с", "со", "из", "от", "о", "об", "обо", "по", "к", "ко",
          "у", "при", "для", "за", "под", "над", "до", "без", "про", "через"}

# Кириллица → латиница в практической схеме: «Табула Раса» сверяется с Tabula Rasa,
# «Абба» — с ABBA. Латиница при переводе остаётся как есть.
_TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})


def _translit(text: str) -> str:
    """Латинская форма ответа: кириллица транслитерируется, латиница не меняется."""
    return normalize(text).translate(_TRANSLIT)


def _matches(got: str, want: str, fuzzy: float, allow_tail: bool = True) -> bool:
    """Совпадает ли догадка с вариантом ответа (обе строки уже нормализованы)."""
    got_tokens = [t for t in got.split() if t not in _FILLERS]
    want_tokens = want.split()
    if _covers(got_tokens, want_tokens) and len(got_tokens) <= len(want_tokens) + 4:
        return True
    if len(want) >= 4 and re.search(rf"(^|\s){re.escape(want)}($|\s)", got):
        return True
    if difflib.SequenceMatcher(None, got, want).ratio() >= fuzzy:
        return True
    if not allow_tail:
        return False
    # опечатка/лишние вводные слова: сравниваем хвост фразы
    for i in range(1, min(4, len(got_tokens))):
        if difflib.SequenceMatcher(None, " ".join(got_tokens[i:]), want).ratio() >= fuzzy:
            return True
    return False


def _answer_forms(want: str) -> list[str]:
    """Ответ и он же без ведущего предлога, если предлог не в счёт."""
    tokens = want.split()
    if len(tokens) > 1 and tokens[0] in _PREPS:
        return [want, " ".join(tokens[1:])]
    return [want]


def is_correct(answer_text: str, question: dict, fuzzy: float = 0.88) -> bool:
    """Считается ли ответ верным: по словам, подстрокой, с опечаткой или транслитом."""
    got = normalize(answer_text)
    if not got:
        return False
    variants = [question["answer"]] + question.get("aliases", [])
    for variant in variants:
        want = normalize(variant)
        if not want:
            continue
        for target in _answer_forms(want):
            forms = [(got, target, True)]
            # транслит нужен только когда ответ и догадка в разных алфавитах; хвостовое
            # правило прощает лишние слова и на транслите ловит чужие смыслы (Парки/Linkin Park)
            if bool(_CYR.search(got)) != bool(_CYR.search(target)):
                forms.append((_translit(got), _translit(target), False))
            if any(_matches(g, w, fuzzy, allow_tail) for g, w, allow_tail in forms):
                return True
    return False