#!/usr/bin/env python3
"""Импорт паков gotquestions.online в файлы `packs/<id>.json`.

    python3 tools/gotquestions.py pick --pages 5 --per-bucket 5
    python3 tools/gotquestions.py fetch 340 5811 --dry-run
    python3 tools/gotquestions.py fetch 340 5811 --packs-dir packs

Сайт отдаёт страницу пака целиком (вопросы, ответы, «Зачет», комментарии,
авторы) и разрешает обход всего, кроме `/search`; каталог читаем только для
выбора кандидатов, по одной странице за запрос.
"""

from __future__ import annotations

import argparse
import html as htmllib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
from matching import normalize  # noqa: E402
from packs import difficulty_label  # noqa: E402

SITE = "https://gotquestions.online"
UA = "quizbot-importer/1.0 (+https://github.com/damisul/quizbot)"

# лицензии CC: сайт по умолчанию даёт BY-NC-ND, отдельные авторы — другие CC;
# не-CC лицензия клуба «Мозговорот» в импорт не идёт
LICENSE_NAMES = {
    "by": "CC BY 4.0",
    "by-sa": "CC BY-SA 4.0",
    "by-nd": "CC BY-ND 4.0",
    "by-nc": "CC BY-NC 4.0",
    "by-nc-sa": "CC BY-NC-SA 4.0",
    "by-nc-nd": "CC BY-NC-ND 4.0",
}
DEFAULT_LICENSE = "CC BY-NC-ND 4.0"
ALLOWED_LICENSES = set(LICENSE_NAMES.values())
CLUB_LICENSE = "Мозговорот"

# с каких каталогов начинать подбор паков
EDITOR_PERSONS = {
    413: "Александр Печеный",
    1923: "Александр Бережинский",
    42: "Владимир Цвингли",
    41: "Владислав Король",
}
NOISE = {"Показать ответ", "expand_more", "thumb_up", "thumb_down",
         "bookmark", "share", "content_copy", "info"}
MAX_QUESTION_CHARS = 900
MAX_COMMENT_CHARS = 3000

_last_request = 0.0
CACHE_DIR = BASE / "tmp" / "gotquestions"


def fetch_html(url: str) -> str:
    """Скачать страницу с паузой между запросами и повторами при сбоях."""
    global _last_request
    last_error: Exception | None = None
    for attempt in range(4):
        pause = 1.0 - (time.time() - _last_request)
        if pause > 0:
            time.sleep(pause)
        request = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                _last_request = time.time()
                return response.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            time.sleep(3 * (attempt + 1))
    raise urllib.error.URLError(str(last_error))


def cached_fetch(url: str, name: str) -> str:
    """Скачать страницу и положить в tmp/, повторные запуски читают кэш."""
    path = CACHE_DIR / name
    if path.exists():
        return path.read_text(encoding="utf-8")
    html = fetch_html(url)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return html


def clean_lines(chunk: str) -> list[str]:
    """HTML → строки текста (теги становятся разделителями)."""
    chunk = re.sub(r"<(script|style).*?</\1>", " ", chunk, flags=re.S)
    text = re.sub(r"<[^>]+>", "\n", chunk)
    return [line for line in (htmllib.unescape(x).strip() for x in text.split("\n")) if line]


def parse_catalog(html: str) -> list[dict]:
    """Карточки паков из выдачи каталога: id, название, сложность, вопросов."""
    packs = []
    for card in html.split('<div class="card')[1:]:
        match = re.search(r'href="/pack/(\d+)"[^>]*>(.*?)</a>', card, re.S)
        if not match:
            continue
        title = htmllib.unescape(re.sub(r"<[^>]+>", "", match.group(2))).strip()
        lines = clean_lines(card)
        count = 0
        diffs = []
        for index, line in enumerate(lines):
            if line == "вопросов" and index and lines[index - 1].isdigit():
                count = int(lines[index - 1])
            if "сложность" in line:
                for following in lines[index + 1:]:
                    if re.fullmatch(r"\d+(?:\.\d+)?", following):
                        diffs.append(float(following))
                    elif following != "·":
                        break
        packs.append({
            "id": int(match.group(1)),
            "title": title,
            "count": count,
            "difficulty": sum(diffs) / len(diffs) if diffs else None,
        })
    return packs


def parse_question(block: str) -> dict:
    """Один блок `<div id="question-N">` → поля вопроса или причина пропуска."""
    match = re.search(r'<div id="question-(\d+)"', block)
    if not match:
        return {"skip": "нет разметки"}
    qid = int(match.group(1))
    if ("Раздаточный материал" in block or "<img" in block
            or "<audio" in block or "<video" in block):
        return {"id": qid, "skip": "раздатка"}

    lines = clean_lines(block)
    start = next((i for i, line in enumerate(lines) if re.fullmatch(r"Вопрос \d+", line)), None)
    if start is None:
        return {"id": qid, "skip": "нет разметки"}
    try:
        end = lines.index("Показать ответ", start)
    except ValueError:
        end = len(lines)
    question_text = "\n".join(lines[start + 1:end]).strip()

    fields: dict[str, str] = {}
    for offset, line in enumerate(lines[end:]):
        for key, labels in (("answer", ("Ответ",)),
                            ("zachet", ("Зачет", "Зачёт")),
                            ("comment", ("Комментарий",)),
                            ("source", ("Источник", "Источники"))):
            if key in fields:
                continue
            for label in labels:
                if line == label or line.startswith(label + ":"):
                    value = line[len(label) + 1:].strip()
                    if not value:
                        value = next((nxt for nxt in lines[end + offset + 1:]
                                      if nxt not in NOISE), "")
                    fields[key] = value
                    break

    authors = re.findall(r'href="/person/\d+"[^>]*>([^<]+)</a>', block)
    author = htmllib.unescape(authors[-1]).strip() if authors else ""
    if not question_text:
        return {"id": qid, "skip": "нет текста"}
    return {
        "id": qid,
        "question": question_text,
        "answer": fields.get("answer", ""),
        "zachet": fields.get("zachet", ""),
        "comment": fields.get("comment", ""),
        "source": fields.get("source", ""),
        "author": author,
    }


def parse_pack(html: str) -> dict:
    """Метаданные пака и его вопросы."""
    title_match = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S)
    title = htmllib.unescape(re.sub(r"<[^>]+>", "", title_match.group(1))).strip() \
        if title_match else ""
    editors_match = re.search(r"Редакторы:\s*</span>(.*?)</div>", html, re.S)
    editors = []
    if editors_match:
        names = htmllib.unescape(re.sub(r"<[^>]+>", "", editors_match.group(1)))
        editors = [name.strip() for name in names.split(",") if name.strip()]
    truedl_match = re.search(r"TrueDL</div><div[^>]*>([\d.]+)</div>", html)
    truedl = float(truedl_match.group(1)) if truedl_match else None
    questions = [parse_question(block)
                 for block in re.split(r'(?=<div id="question-\d+")', html)[1:]]
    return {"title": title, "editors": editors, "truedl": truedl, "questions": questions}


def clean_answer(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip().strip(".")


def split_aliases(value: str, answer: str) -> list[str]:
    """«Зачет: А; Б и т.д.» → алиасы без пустых и повторов."""
    aliases = []
    for part in re.split(r";", value or ""):
        part = re.sub(r"\s*и т\.?\s*д\.?$", "", part).strip()
        part = clean_answer(part)
        if not part or normalize(part) == normalize(answer):
            continue
        if any(normalize(part) == normalize(existing) for existing in aliases):
            continue
        aliases.append(part)
    return aliases


def convert_question(parsed: dict, seen: set[str], max_words: int,
                     license_name: str) -> tuple[dict | None, str]:
    """Вопрос из пака → наша запись или причина отбраковки."""
    if parsed.get("skip"):
        return None, parsed["skip"]
    text = re.sub(r"[ \t]+", " ", parsed["question"]).strip()
    if len(text) > MAX_QUESTION_CHARS:
        return None, "длинный текст"
    answer = clean_answer(parsed.get("answer", ""))
    if not answer:
        return None, "нет ответа"
    if len(answer.split()) > max_words:
        return None, "длинный ответ"
    key = normalize(text)
    if key in seen:
        return None, "дубль"
    seen.add(key)
    comment = re.sub(r"\s+", " ", parsed.get("comment", "")).strip()
    return {
        "id": f"gq{parsed['id']}",
        "question": text,
        "answer": answer,
        "aliases": split_aliases(parsed.get("zachet", ""), answer),
        "comment": comment[:MAX_COMMENT_CHARS],
        "source": parsed.get("source", "").strip(),
        "author": parsed.get("author", "").strip(),
        "license": license_name,
    }, ""


def load_licenses() -> dict[str, str]:
    """Карта «автор → лицензия» со страницы `/copyright`.

    Перечисленные авторы получают свою лицензию, остальные — лицензию сайта
    по умолчанию (CC BY-NC-ND).
    """
    html = cached_fetch(f"{SITE}/copyright", "copyright.html")
    mapping = {}
    for block in re.findall(r"<li[^>]*>(.*?)</li>", html, re.S):
        people = re.findall(r'href="/person/\d+"[^>]*>([^<]+)</a>', block)
        if not people:
            continue
        cc = re.search(r"creativecommons\.org/licenses/([a-z-]+)/4\.0", block)
        if cc:
            name = LICENSE_NAMES.get(cc.group(1), "unknown")
        elif "Мозговорот" in block:
            name = CLUB_LICENSE
        else:
            name = "unknown"
        for person in people:
            mapping[htmllib.unescape(person).strip()] = name
    return mapping


def license_of(author: str, licenses: dict[str, str]) -> str:
    return licenses.get((author or "").strip(), DEFAULT_LICENSE)


def license_reason(editors: list[str], licenses: dict[str, str]) -> str:
    """Пустая строка — пак подходит; иначе причина отказа."""
    if not editors:
        return "редакторы не найдены"
    bad = [f"{editor} ({license_of(editor, licenses)})" for editor in editors
           if license_of(editor, licenses) not in ALLOWED_LICENSES]
    return "лицензия не разрешена: " + ", ".join(bad) if bad else ""


def load_base_texts() -> set[str]:
    path = BASE / "questions.json"
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    questions = data["questions"] if isinstance(data, dict) else data
    return {normalize(q["question"]) for q in questions}


def collect_catalog(person: str | None, pages: int) -> dict[int, dict]:
    """Карточки паков из каталога: по редактору или из общего списка."""
    candidates: dict[int, dict] = {}
    for page in range(1, pages + 1):
        if person:
            url = (f"{SITE}/search?type=packages&editor={person}&author={person}"
                   "&or=true&sSort=uDate")
        else:
            url = f"{SITE}/search?type=packages"
        if page > 1:
            url += f"&page={page}"
        try:
            html = fetch_html(url)
        except urllib.error.URLError as exc:
            print(f"каталог стр. {page}: {exc}")
            break
        packs = parse_catalog(html)
        if not packs:
            break
        for pack in packs:
            candidates.setdefault(pack["id"], pack)
    return candidates


def print_candidates(args, eligible: list[dict]) -> None:
    buckets: dict[str, list[dict]] = {"лёгкий": [], "средний": [], "сложный": []}
    for pack in eligible:
        buckets[difficulty_label(pack["truedl"])].append(pack)
    chosen = []
    for label, packs in buckets.items():
        print(f"\n{label}: подходят {len(packs)}")
        for pack in packs[:args.per_bucket]:
            print(f"  {pack['id']} · {pack['title']} · TrueDL {pack['truedl']:.1f} · "
                  f"{pack['count']} вопр.")
            chosen.append(pack["id"])
    print("\nСкачать кандидатов (сначала с --dry-run):")
    print(f"  python3 tools/gotquestions.py fetch {' '.join(map(str, chosen))} --dry-run")


def cmd_pick(args) -> int:
    licenses = load_licenses()
    candidates = collect_catalog(None if args.all else args.editors.split(",")[0], args.pages)
    if not args.all:
        for person in args.editors.split(",")[1:]:
            candidates.update(collect_catalog(person.strip(), args.pages))

    if args.all:
        # общий каталог: сложность берём с карточки, лицензию проверит fetch
        eligible = [{"id": pack["id"], "title": pack["title"], "count": pack["count"],
                     "truedl": pack["difficulty"]}
                    for pack in sorted(candidates.values(), key=lambda item: item["id"],
                                       reverse=True)
                    if pack["difficulty"] is not None]
        print(f"\nкандидатов {len(candidates)}, со сложностью {len(eligible)}")
        print_candidates(args, eligible)
        return 0

    # каталоги редакторов: карточка не даёт ни TrueDL, ни настоящих редакторов —
    # берём их со страницы пака и сразу отсеиваем паки не под разрешённой лицензией
    eligible = []
    rejected = 0
    for pack_id in sorted(candidates, reverse=True):
        try:
            html = cached_fetch(f"{SITE}/pack/{pack_id}", f"pack-{pack_id}.html")
        except urllib.error.URLError as exc:
            print(f"пак {pack_id}: не скачался — {exc}")
            continue
        parsed = parse_pack(html)
        if license_reason(parsed["editors"], licenses):
            rejected += 1
            continue
        if parsed["truedl"] is None:
            continue
        eligible.append({
            "id": pack_id,
            "title": parsed["title"] or candidates[pack_id]["title"],
            "count": len(parsed["questions"]),
            "truedl": parsed["truedl"],
        })
    print(f"\nкандидатов {len(candidates)}, по лицензии подходят {len(eligible)} "
          f"(отброшено {rejected})")
    print_candidates(args, eligible)
    return 0


def cmd_fetch(args) -> int:
    packs_dir = Path(args.packs_dir)
    licenses = load_licenses()
    seen = load_base_texts()
    totals = Counter()
    for pack_id in args.ids:
        try:
            html = cached_fetch(f"{SITE}/pack/{pack_id}", f"pack-{pack_id}.html")
        except urllib.error.URLError as exc:
            print(f"пак {pack_id}: не скачался — {exc}")
            continue
        parsed = parse_pack(html)
        reason = license_reason(parsed["editors"], licenses)
        if reason:
            print(f"пак {pack_id} «{parsed['title']}»: пропущен — {reason}")
            totals["паков пропущено"] += 1
            continue
        questions = []
        skipped = Counter()
        for item in parsed["questions"]:
            author_license = license_of(item.get("author", ""), licenses)
            if author_license not in ALLOWED_LICENSES:
                skipped["лицензия автора"] += 1
                continue
            question, why = convert_question(item, seen, args.max_answer_words,
                                             author_license)
            if question:
                questions.append(question)
            else:
                skipped[why] += 1
        truedl = parsed["truedl"]
        total = len(parsed["questions"])
        print(f"пак {pack_id} «{parsed['title']}» [TrueDL {truedl}] {parsed['editors']}: "
              f"вопросов {total}, оставлено {len(questions)}, "
              f"отброшено {total - len(questions)}")
        for why, count in sorted(skipped.items(), key=lambda item: -item[1]):
            print(f"    {why}: {count}")
        if not questions:
            print("    пак пустой после фильтра — не сохраняю")
            continue
        if args.dry_run:
            continue
        packs_dir.mkdir(parents=True, exist_ok=True)
        pack = {
            "pack": {
                "id": pack_id,
                "title": parsed["title"],
                "truedl": truedl,
                "difficulty": difficulty_label(truedl),
                "editors": parsed["editors"],
                "source": f"{SITE}/pack/{pack_id}",
                "license": ", ".join(sorted({question["license"] for question in questions})),
            },
            "questions": questions,
        }
        path = packs_dir / f"{pack_id}.json"
        path.write_text(json.dumps(pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"    записано: {path} ({len(questions)} вопросов)")
        totals["вопросов сохранено"] += len(questions)
    if not args.dry_run:
        print(f"\nитого: сохранено {totals['вопросов сохранено']} вопросов")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    pick = sub.add_parser("pick", help="кандидаты 5/5/5 из каталогов редакторов")
    pick.add_argument("--editors", default=",".join(str(x) for x in EDITOR_PERSONS),
                      help="person-id редакторов через запятую")
    pick.add_argument("--pages", type=int, default=5, help="страниц каталога на редактора")
    pick.add_argument("--per-bucket", type=int, default=5, help="паков на каждую сложность")
    pick.add_argument("--all", action="store_true",
                      help="скан общего каталога: сложность с карточки, без проверки паков")
    pick.set_defaults(func=cmd_pick)

    fetch = sub.add_parser("fetch", help="скачать и сконвертировать паки")
    fetch.add_argument("ids", nargs="+", type=int, help="id паков из /pack/<id>")
    fetch.add_argument("--packs-dir", default=str(BASE / "packs"))
    fetch.add_argument("--max-answer-words", type=int, default=6)
    fetch.add_argument("--dry-run", action="store_true", help="только отчёт")
    fetch.set_defaults(func=cmd_fetch)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())