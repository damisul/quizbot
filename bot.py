#!/usr/bin/env python3
"""Квиз-бот для группового чата «Лампочки Ильича».

Логика: по расписанию бот публикует вопрос ЧГК-формата, участники пишут ответы
в чат, бот сверяет их с ответом и алиасами. Первый верный ответ — поздравление
и сразу следующий вопрос. Если никто не угадал — по таймауту бот показывает
ответ. Ведётся таблица счёта (/top).

Запуск: python3 bot.py            (обычный режим, long polling)
        python3 bot.py --selftest (проверка сопоставления ответов, без сети)
"""

from __future__ import annotations

import difflib
import json
import os
import random
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("QUIZBOT_DB") or (BASE / "quizbot.db"))
QUESTIONS_PATH = Path(os.environ.get("QUIZBOT_QUESTIONS") or (BASE / "questions.json"))

TZ_UFA = timezone(timedelta(hours=5))

# ---- настройки из окружения -------------------------------------------------

def _setting(name: str, default: str) -> str:
    env = os.environ.get(name)
    if env:
        return env
    f = BASE / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return default


TOKEN = _setting("QUIZBOT_TOKEN", "")
CHAT_ID = int(_setting("QUIZBOT_CHAT", "-1001966488076"))
ANSWER_WINDOW = int(_setting("QUIZBOT_WINDOW", "1800"))  # секунд на ответ (30 мин)
FUZZY = float(_setting("QUIZBOT_FUZZY", "0.88"))        # порог схожести строк
ADMIN_IDS = {int(x) for x in _setting("QUIZBOT_ADMINS", "1526118176").split(",") if x.strip()}
ANSWER_HINT = _setting("QUIZBOT_HINT", "Пишите ответ прямо в чат — я слежу за сообщениями.")


def _hhmm(name: str, default: str) -> int:
    """Время в минутах от полуночи (чтобы не путать модуль time и datetime.time)."""
    hh, mm = (int(x) for x in _setting(name, default).split(":"))
    return hh * 60 + mm


DAY_START = _hhmm("QUIZBOT_START", "10:00")   # первый вопрос дня
DAY_END = _hhmm("QUIZBOT_END", "20:30")       # дальше бот молчит


def _minutes(now: datetime) -> int:
    return now.hour * 60 + now.minute


def in_day(now: datetime) -> bool:
    """Внутри окна рассылки 10:00–20:30."""
    return DAY_START <= _minutes(now) < DAY_END


def can_ask(now: datetime) -> bool:
    """Можно ли начать новый вопрос: окно открыто и раунд успеет закрыться до 20:30."""
    return DAY_START <= _minutes(now) < DAY_END - ANSWER_WINDOW // 60

# ---- база ------------------------------------------------------------------

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS rounds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            qid TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            message_id INTEGER,
            started_at REAL NOT NULL,
            deadline REAL,
            closed INTEGER DEFAULT 0,
            winner_id INTEGER,
            winner_name TEXT
        );
        CREATE TABLE IF NOT EXISTS scores (
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            points INTEGER DEFAULT 0,
            correct INTEGER DEFAULT 0,
            wrong INTEGER DEFAULT 0,
            last_ts REAL,
            PRIMARY KEY (user_id)
        );
        CREATE TABLE IF NOT EXISTS state (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    conn.commit()
    return conn


def state_get(conn, key: str, default=None):
    row = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def state_set(conn, key: str, value) -> None:
    conn.execute(
        "INSERT INTO state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )
    conn.commit()


# ---- сопоставление ответов -------------------------------------------------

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


def is_correct(answer_text: str, question: dict) -> bool:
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
        if difflib.SequenceMatcher(None, got, want).ratio() >= FUZZY:
            return True
        # опечатка/лишние вводные слова: сравниваем хвост фразы
        for i in range(1, min(4, len(got_tokens))):
            if difflib.SequenceMatcher(None, " ".join(got_tokens[i:]), want).ratio() >= FUZZY:
                return True
    return False


# ---- Telegram --------------------------------------------------------------

def api(method: str, **params):
    token = TOKEN
    if not token:
        raise RuntimeError("QUIZBOT_TOKEN не задан")
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def send(text: str, reply_to: int | None = None, chat_id: int | None = None) -> dict:
    params = {"chat_id": chat_id or CHAT_ID, "text": text, "disable_web_page_preview": "true"}
    if reply_to:
        params["reply_to_message_id"] = reply_to
        params["allow_sending_without_reply"] = "true"
    return api("sendMessage", **params)


def send_typing(chat_id: int | None = None) -> None:
    try:
        api("sendChatAction", chat_id=chat_id or CHAT_ID, action="typing")
    except Exception:
        pass


def display_name(msg: dict) -> str:
    user = msg.get("from") or {}
    if user.get("username"):
        return "@" + user["username"]
    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)
    return name or str(user.get("id", "кто-то"))


# ---- вопросы ---------------------------------------------------------------

def load_questions() -> list[dict]:
    data = json.loads(QUESTIONS_PATH.read_text(encoding="utf-8"))
    questions = data["questions"] if isinstance(data, dict) else data
    ids = [q["id"] for q in questions]
    if len(set(ids)) != len(ids):
        raise SystemExit("questions.json: повторяющиеся id")
    return questions


def pick_question(conn) -> dict | None:
    questions = load_questions()
    used = set(state_get(conn, "used", []))
    fresh = [q for q in questions if q["id"] not in used]
    if not fresh:                     # круг закончился — начинаем заново
        state_set(conn, "used", [])
        fresh = questions
    question = random.choice(fresh)
    state_set(conn, "used", sorted(used | {question["id"]}))
    return question


def active_round(conn):
    return conn.execute("SELECT * FROM rounds WHERE closed=0 ORDER BY id DESC LIMIT 1").fetchone()


def ask_question(conn) -> None:
    question = pick_question(conn)
    if not question:
        return
    text = f"❓ Викторина\n\n{question['question']}\n\n{ANSWER_HINT}"
    sent = send(text)
    message_id = sent.get("result", {}).get("message_id")
    now = time.time()
    conn.execute(
        "INSERT INTO rounds(qid, chat_id, message_id, started_at, deadline) VALUES(?,?,?,?,?)",
        (question["id"], CHAT_ID, message_id, now, now + ANSWER_WINDOW),
    )
    conn.commit()
    print(f"[{datetime.now(TZ_UFA):%H:%M}] вопрос {question['id']} отправлен (msg {message_id})", flush=True)


def close_round(conn, row, reveal: bool = True) -> None:
    question = next((q for q in load_questions() if q["id"] == row["qid"]), None)
    conn.execute("UPDATE rounds SET closed=1 WHERE id=?", (row["id"],))
    conn.commit()
    if not question:
        return
    if reveal:
        comment = f"\n\n{question['comment']}" if question.get("comment") else ""
        send(f"Ответ: {question['answer']}.{comment}", reply_to=row["message_id"])


# ---- обработка сообщений ---------------------------------------------------

_last_answer_ts: dict[int, float] = {}


def handle_message(conn, msg: dict) -> None:
    chat = msg.get("chat") or {}
    if chat.get("id") != CHAT_ID:
        return
    if (msg.get("from") or {}).get("is_bot"):
        return
    text = (msg.get("text") or "").strip()
    if not text:
        return

    row = active_round(conn)
    lowered = text.casefold()

    if lowered.startswith("/"):
        command = lowered.split()[0].split("@")[0]

        if command in ("/top", "/rating", "/счет", "/счёт"):
            rows = conn.execute(
                "SELECT name, points, correct, wrong FROM scores ORDER BY points DESC, correct DESC LIMIT 10"
            ).fetchall()
            if not rows:
                send("Пока никто не набрал очков.")
                return
            lines = [f"{i}. {r['name']} — {r['points']}" for i, r in enumerate(rows, 1)]
            send("🏆 Счёт:\n\n" + "\n".join(lines))
            return

        if command == "/quiz":
            if (msg.get("from") or {}).get("id") not in ADMIN_IDS:
                return
            if row:
                close_round(conn, row)
            ask_question(conn)
            return

        if command in ("/skip", "/answer"):
            if (msg.get("from") or {}).get("id") not in ADMIN_IDS:
                return
            if row:
                close_round(conn, row)
            return

        if command in ("/help", "/start"):
            send(
                "Я задаю вопросы из базы ЧГК. Правильный ответ — пишите прямо в чат "
                "(опечатки прощаю). За верный ответ +1. /top — таблица счёта."
            )
            return
        return

    if not row:
        return

    user = msg.get("from") or {}
    uid = user.get("id")
    now = time.time()
    if now - _last_answer_ts.get(uid, 0) < 2:
        return
    _last_answer_ts[uid] = now

    question = next((q for q in load_questions() if q["id"] == row["qid"]), None)
    if not question:
        return

    if is_correct(text, question):
        name = display_name(msg)
        conn.execute(
            "INSERT INTO scores(user_id, name, points, correct) VALUES(?,?,1,1) "
            "ON CONFLICT(user_id) DO UPDATE SET points=points+1, correct=correct+1, name=excluded.name",
            (uid, name),
        )
        conn.execute(
            "UPDATE rounds SET closed=1, winner_id=?, winner_name=? WHERE id=?", (uid, name, row["id"])
        )
        conn.commit()
        conn.execute(
            "INSERT INTO scores(user_id, name, wrong) VALUES(?,?,0) "
            "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name",
            (uid, name),
        )
        conn.commit()
        comment = f"\n{question['comment']}" if question.get("comment") else ""
        send(f"✅ Верно, {name}! Ответ: {question['answer']}. +1 очко.{comment}",
             reply_to=msg.get("message_id"))
        now_dt = datetime.now(TZ_UFA)
        if can_ask(now_dt):
            ask_question(conn)                       # сразу следующий вопрос
        elif in_day(now_dt):
            send("На сегодня последний вопрос закрыт — продолжим завтра в "
                 f"{DAY_START // 60:02d}:{DAY_START % 60:02d}.")
        else:
            send(f"Вопросов на сегодня больше нет — продолжим завтра в "
                 f"{DAY_START // 60:02d}:{DAY_START % 60:02d}.")
        return

    conn.execute(
        "INSERT INTO scores(user_id, name, wrong) VALUES(?,?,1) "
        "ON CONFLICT(user_id) DO UPDATE SET wrong=wrong+1, name=excluded.name",
        (uid, display_name(msg)),
    )
    conn.commit()


# ---- планировщик -----------------------------------------------------------
#
# Режим «конвейер»: пока окно 10:00–20:30 открыто, в чате всегда висит ровно один
# вопрос. Закрылся раунд (верный ответ или истекли 30 минут) — сразу новый вопрос.
# Новый вопрос не начинается позже 20:00, чтобы последний раунд закрылся до 20:30.

def tick(conn, now: datetime) -> str:
    """Один шаг планировщика. Возвращает описание действия (для логов и тестов)."""
    row = active_round(conn)
    if row and row["deadline"] is not None and time.time() > row["deadline"]:
        close_round(conn, row)          # показать ответ
        row = None
        action = "reveal"
    else:
        action = "idle"

    if row is None and can_ask(now):
        ask_question(conn)              # сразу следующий вопрос
        action = "reveal+ask" if action == "reveal" else "ask"
    return action


def scheduler(conn) -> None:
    print(f"планировщик запущен: вопросы с {DAY_START // 60:02d}:{DAY_START % 60:02d} "
          f"до {DAY_END // 60:02d}:{DAY_END % 60:02d}, окно ответа {ANSWER_WINDOW // 60} мин", flush=True)
    while True:
        try:
            action = tick(conn, datetime.now(TZ_UFA))
            if action != "idle":
                print(f"[{datetime.now(TZ_UFA):%H:%M}] {action}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print("scheduler error:", exc, flush=True)
        time.sleep(15)


# ---- основной цикл ---------------------------------------------------------

def run() -> None:
    if not TOKEN:
        raise SystemExit("Нет токена: создайте .env с QUIZBOT_TOKEN=<токен>")
    conn = db()
    me = api("getMe").get("result", {})
    print(f"запущен как @{me.get('username')}, чат {CHAT_ID}", flush=True)
    threading.Thread(target=scheduler, args=(conn,), daemon=True).start()

    offset = state_get(conn, "offset", 0)
    while True:
        try:
            resp = api("getUpdates", offset=offset, timeout=50, allowed_updates=json.dumps(["message"]))
            for update in resp.get("result", []):
                offset = update["update_id"] + 1
                state_set(conn, "offset", offset)
                if "message" in update:
                    handle_message(conn, update["message"])
        except Exception as exc:  # noqa: BLE001
            print("polling error:", exc, flush=True)
            time.sleep(5)


# ---- самопроверка ----------------------------------------------------------

def selftest() -> None:
    sample = {
        "id": "t1",
        "question": "Какая страна вытянута вдоль Анд и имеет пустыню Атакама?",
        "answer": "Чили",
        "aliases": ["Республика Чили"],
    }
    good = ["Чили", "чили", "ЧИЛИ!", "это чили", "чилли", "республика чили", "Чили."]
    bad = ["Перу", "Аргентина", "", "чи", "бразилия"]
    ok = True
    for text in good:
        if not is_correct(text, sample):
            print("FAIL, не принят верный ответ:", repr(text))
            ok = False
    for text in bad:
        if is_correct(text, sample):
            print("FAIL, принят неверный ответ:", repr(text))
            ok = False
    questions = load_questions()
    print(f"вопросов в базе: {len(questions)}")
    missing = [q["id"] for q in questions if not q.get("answer") or not q.get("question")]
    if missing:
        print("FAIL, некорректные вопросы:", missing)
        ok = False
    print("selftest:", "OK" if ok else "ОШИБКИ")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    elif "--ask" in sys.argv:
        # разовая отправка вопроса (проверка после установки): python3 bot.py --ask
        connection = db()
        try:
            ask_question(connection)
        except Exception as exc:  # noqa: BLE001
            print("не удалось отправить вопрос:", exc)
            print("проверьте: бот добавлен в группу как админ? chat_id в .env верный?")
            sys.exit(1)
    else:
        run()