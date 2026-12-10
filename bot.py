#!/usr/bin/env python3
"""Квиз-бот для группового чата «Лампочки Ильича».

Логика: по расписанию бот публикует вопрос ЧГК-формата, участники отвечают на него
реплаем, бот сверяет ответ с ответом и алиасами. Первый верный ответ — поздравление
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
ANSWER_HINT = _setting("QUIZBOT_HINT",
                       "Отвечайте ответом на это сообщение — другие сообщения я не считаю.")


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
        CREATE TABLE IF NOT EXISTS daily (
            day TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            points INTEGER DEFAULT 0,
            correct INTEGER DEFAULT 0,
            wrong INTEGER DEFAULT 0,
            PRIMARY KEY (day, user_id)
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


# ---- дневная статистика ----------------------------------------------------

def day_key(now: datetime | None = None) -> str:
    return (now or datetime.now(TZ_UFA)).strftime("%Y-%m-%d")


def ensure_day(conn, now: datetime | None = None) -> str:
    """Начать новый день: при смене даты дневная статистика обнуляется."""
    today = day_key(now)
    if state_get(conn, "day") != today:
        conn.execute("DELETE FROM daily")
        conn.commit()
        state_set(conn, "day", today)
    return today


def send_day_summary(conn, now: datetime | None = None) -> bool:
    """Итоги дня в чат — один раз за день. Возвращает, отправлены ли они сейчас."""
    today = day_key(now)
    if state_get(conn, "summary_sent") == today:
        return False
    rows = conn.execute(
        "SELECT name, points FROM daily WHERE day=? AND points > 0 "
        "ORDER BY points DESC, correct DESC LIMIT 10",
        (today,),
    ).fetchall()
    if rows:
        lines = [f"{i}. {r['name']} — {r['points']}" for i, r in enumerate(rows, 1)]
        send("🏁 Итоги дня:\n\n" + "\n".join(lines))
    else:
        send("🏁 Итоги дня: сегодня никто не ответил.")
    state_set(conn, "summary_sent", today)
    return True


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
    return random.choice(fresh)


def active_round(conn):
    return conn.execute("SELECT * FROM rounds WHERE closed=0 ORDER BY id DESC LIMIT 1").fetchone()


ASK_LOCK = threading.Lock()


def ask_question(conn) -> bool:
    """Задать следующий вопрос, если другого открытого нет. Возвращает, задан ли он."""
    # опрос и планировщик работают в разных потоках: без блокировки оба могут
    # увидеть «открытых раундов нет» и задать два вопроса подряд
    with ASK_LOCK:
        if active_round(conn):
            return False
        question = pick_question(conn)
        if not question:
            return False
        text = f"❓ Викторина\n\n{question['question']}\n\n{ANSWER_HINT}"
        sent = send(text)
        message_id = sent.get("result", {}).get("message_id")
        used = set(state_get(conn, "used", []))
        state_set(conn, "used", sorted(used | {question["id"]}))
        now = time.time()
        conn.execute(
            "INSERT INTO rounds(qid, chat_id, message_id, started_at, deadline) VALUES(?,?,?,?,?)",
            (question["id"], CHAT_ID, message_id, now, now + ANSWER_WINDOW),
        )
        conn.commit()
        print(f"[{datetime.now(TZ_UFA):%H:%M}] вопрос {question['id']} отправлен (msg {message_id})",
              flush=True)
        return True


def close_round(conn, row, reveal: bool = True) -> bool:
    """Закрыть раунд. Возвращает False, если его уже закрыл другой поток."""
    question = next((q for q in load_questions() if q["id"] == row["qid"]), None)
    closed = conn.execute("UPDATE rounds SET closed=1 WHERE id=? AND closed=0", (row["id"],)).rowcount
    conn.commit()
    if not closed:
        return False
    if not question:
        return True
    if reveal:
        comment = f"\n\n{question['comment']}" if question.get("comment") else ""
        send(f"Ответ: {question['answer']}.{comment}", reply_to=row["message_id"])
    return True


# ---- обработка сообщений ---------------------------------------------------

_last_answer_ts: dict[int, float] = {}


# ---- состояние бота и админские команды ------------------------------------

def is_stopped(conn) -> bool:
    return bool(state_get(conn, "stopped", False))


def paused_until(conn) -> float | None:
    """Метка времени, до которой действует пауза (None — паузы нет)."""
    until = state_get(conn, "paused_until")
    if not until:
        return None
    until = float(until)
    return until if time.time() < until else None


def next_day_start(now: datetime) -> datetime:
    """Ближайшее наступление окна (сегодняшнее или завтрашнее 10:00)."""
    start = now.replace(hour=DAY_START // 60, minute=DAY_START % 60, second=0, microsecond=0)
    return start if now < start else start + timedelta(days=1)


def pretty_time(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ_UFA).strftime("%d.%m в %H:%M")


def is_chat_admin(msg: dict) -> bool:
    """Админ группы или бота: список QUIZBOT_ADMINS + статус в чате."""
    uid = (msg.get("from") or {}).get("id")
    if not uid:
        return False
    if uid in ADMIN_IDS:
        return True
    try:
        result = api("getChatMember", chat_id=CHAT_ID, user_id=uid).get("result") or {}
        return result.get("status") in ("creator", "administrator")
    except Exception:  # noqa: BLE001
        return False


def close_active(conn, note: str | None = None) -> bool:
    """Закрыть текущий раунд (с показом ответа) и, если нужно, оставить сообщение."""
    row = active_round(conn)
    if row:
        close_round(conn, row)
    if note:
        send(note)
    return bool(row)


def maybe_ask(conn) -> bool:
    """Задать вопрос, если бот не остановлен/на паузе и окно открыто."""
    if is_stopped(conn) or paused_until(conn):
        return False
    if active_round(conn):
        return False
    if not can_ask(datetime.now(TZ_UFA)):
        send(f"Сейчас вопросов нет: окно {DAY_START // 60:02d}:{DAY_START % 60:02d}–"
             f"{DAY_END // 60:02d}:{DAY_END % 60:02d} по Уфе.")
        return False
    return ask_question(conn)


HELP_TEXT = (
    "Я задаю вопросы из базы ЧГК. Отвечайте ответом на сообщение с вопросом, "
    "другие сообщения я не считаю (опечатки прощаю). За верный ответ +1.\n\n"
    "/top — таблица счёта\n"
    "/help — эта справка\n\n"
    "Команды админов группы:\n"
    "/pause — пауза до завтрашнего утра\n"
    "/resume — снять паузу\n"
    "/stop — остановить бота\n"
    "/start — запустить снова\n"
    "/next — закрыть вопрос с ответом и задать другой"
)

ADMIN_COMMANDS = [
    {"command": "top", "description": "Таблица счёта"},
    {"command": "next", "description": "Заменить вопрос на другой"},
    {"command": "help", "description": "Справка"},
    {"command": "pause", "description": "Пауза до завтрашнего утра"},
    {"command": "resume", "description": "Снять паузу"},
    {"command": "stop", "description": "Остановить бота"},
    {"command": "start", "description": "Запустить бота снова"},
    {"command": "next", "description": "Закрыть вопрос с ответом и задать другой"},
]
PUBLIC_COMMANDS = [
    {"command": "top", "description": "Таблица счёта"},
    {"command": "help", "description": "Справка"},
]


def register_commands() -> None:
    """Меню команд: всем — /top и /help, админам группы — полный набор."""
    api("setMyCommands", commands=json.dumps(PUBLIC_COMMANDS, ensure_ascii=False))
    try:
        api("setMyCommands",
            commands=json.dumps(ADMIN_COMMANDS, ensure_ascii=False),
            scope=json.dumps({"type": "chat_administrators", "chat_id": CHAT_ID}))
    except Exception as exc:  # noqa: BLE001
        print("меню для админов группы не установлено:", exc, flush=True)
        print("это ожидаемо, пока бот не добавлен в группу админом — "
              "повторите `bot.py --set-commands` после добавления", flush=True)
    else:
        print("меню команд обновлено", flush=True)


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

        if command in ("/stop", "/pause", "/resume", "/start", "/next", "/дальше"):
            if not is_chat_admin(msg):
                if command in ("/stop", "/pause"):
                    send("Это команда админов группы.")
                return

            if command in ("/next", "/дальше"):
                now_dt = datetime.now(TZ_UFA)
                if is_stopped(conn) or paused_until(conn) or not can_ask(now_dt):
                    send(f"Сейчас вопросов нет: окно {DAY_START // 60:02d}:{DAY_START % 60:02d}–"
                         f"{DAY_END // 60:02d}:{DAY_END % 60:02d} по Уфе.")
                    return
                if row and time.time() - row["started_at"] < 10:
                    send("Вопрос только что задан — попробуй через несколько секунд.")
                    return
                if row:
                    close_round(conn, row)      # показать ответ на пропущенный вопрос
                ask_question(conn)
                return

            if command == "/stop":
                state_set(conn, "stopped", True)
                state_set(conn, "paused_until", None)
                close_active(conn, "⏹ Остановлен админом. Чтобы вернуть — /start.")
                return

            if command == "/pause":
                until = next_day_start(datetime.now(TZ_UFA))
                state_set(conn, "paused_until", until.timestamp())
                close_active(conn, f"⏸ Пауза. Вернусь {pretty_time(until.timestamp())}.")
                return

            if command == "/resume":
                if is_stopped(conn):
                    send("Бот остановлен — сначала /start.")
                    return
                was_paused = paused_until(conn)
                state_set(conn, "paused_until", None)
                send("▶️ Пауза снята." if was_paused else "Пауза и не стояла.")
                maybe_ask(conn)
                return

            if command == "/start":
                state_set(conn, "stopped", False)
                state_set(conn, "paused_until", None)
                if not maybe_ask(conn):
                    send(f"▶️ Запущен. Вопросы — в окне {DAY_START // 60:02d}:{DAY_START % 60:02d}–"
                         f"{DAY_END // 60:02d}:{DAY_END % 60:02d}.")
                return

        if command in ("/help", "/start"):
            send(HELP_TEXT)
            return
        return

    if not row:
        return

    # ответ засчитывается только реплаем на сообщение с текущим вопросом
    reply_to = (msg.get("reply_to_message") or {}).get("message_id")
    if row["message_id"] is None or reply_to != row["message_id"]:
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
        closed = conn.execute(
            "UPDATE rounds SET closed=1, winner_id=?, winner_name=? WHERE id=? AND closed=0",
            (uid, name, row["id"]),
        ).rowcount
        if not closed:                    # раунд уже закрыт: ответ опоздал
            return
        today = ensure_day(conn)
        conn.execute(
            "INSERT INTO scores(user_id, name, points, correct) VALUES(?,?,1,1) "
            "ON CONFLICT(user_id) DO UPDATE SET points=points+1, correct=correct+1, name=excluded.name",
            (uid, name),
        )
        conn.execute(
            "INSERT INTO daily(day, user_id, name, points, correct) VALUES(?,?,?,1,1) "
            "ON CONFLICT(day, user_id) DO UPDATE SET points=points+1, correct=correct+1, "
            "name=excluded.name",
            (today, uid, name),
        )
        conn.commit()
        comment = f"\n{question['comment']}" if question.get("comment") else ""
        send(f"✅ Верно, {name}! Ответ: {question['answer']}. +1 очко.{comment}",
             reply_to=msg.get("message_id"))
        now_dt = datetime.now(TZ_UFA)
        if is_stopped(conn) or paused_until(conn):
            return                                   # бот на паузе — новый не задаём
        if can_ask(now_dt):
            ask_question(conn)                       # сразу следующий вопрос
        else:
            if in_day(now_dt):
                send("На сегодня последний вопрос закрыт — продолжим завтра в "
                     f"{DAY_START // 60:02d}:{DAY_START % 60:02d}.")
            else:
                send(f"Вопросов на сегодня больше нет — продолжим завтра в "
                     f"{DAY_START // 60:02d}:{DAY_START % 60:02d}.")
            send_day_summary(conn, now_dt)           # итоги дня
        return

    name = display_name(msg)
    today = ensure_day(conn)
    conn.execute(
        "INSERT INTO scores(user_id, name, wrong) VALUES(?,?,1) "
        "ON CONFLICT(user_id) DO UPDATE SET wrong=wrong+1, name=excluded.name",
        (uid, name),
    )
    conn.execute(
        "INSERT INTO daily(day, user_id, name, wrong) VALUES(?,?,?,1) "
        "ON CONFLICT(day, user_id) DO UPDATE SET wrong=wrong+1, name=excluded.name",
        (today, uid, name),
    )
    conn.commit()
    left = max(0.0, (row["deadline"] or 0) - time.time())
    minutes = int(left // 60) + (1 if left % 60 else 0)
    left_text = "1 минуту" if minutes == 1 else f"{minutes} мин"
    send(f"❌ Неверно. До автоматического закрытия вопроса осталось {left_text}.",
         reply_to=msg.get("message_id"))


# ---- планировщик -----------------------------------------------------------
#
# Режим «конвейер»: пока окно 10:00–20:30 открыто, в чате всегда висит ровно один
# вопрос. Закрылся раунд (верный ответ или истекли 30 минут) — сразу новый вопрос.
# Новый вопрос не начинается позже 20:00, чтобы последний раунд закрылся до 20:30.

def tick(conn, now: datetime) -> str:
    """Один шаг планировщика. Возвращает описание действия (для логов и тестов)."""
    if in_day(now):
        ensure_day(conn, now)           # старт окна нового дня — обнулить дневную статистику

    # авто-снятие паузы: /pause действует до ближайшего утра
    stored = state_get(conn, "paused_until")
    if stored and time.time() >= float(stored):
        state_set(conn, "paused_until", None)
        send("▶️ Пауза закончилась — продолжаю задавать вопросы.")

    if is_stopped(conn) or paused_until(conn):
        return "frozen"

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
    elif row is None and in_day(now) and not can_ask(now):
        if send_day_summary(conn, now):  # вопросы на сегодня кончились
            action = "summary"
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
    try:
        register_commands()            # меню в клиенте всегда соответствует коду
    except Exception as exc:  # noqa: BLE001
        print(f"меню команд не обновлено ({type(exc).__name__}): {exc}", flush=True)
    # у планировщика своё соединение: одно SQLite-соединение нельзя
    # использовать из двух потоков одновременно
    threading.Thread(target=scheduler, args=(db(),), daemon=True).start()

    offset = state_get(conn, "offset", 0)
    delay = 5                          # пауза перед повтором после сетевой ошибки
    while True:
        try:
            resp = api("getUpdates", offset=offset, timeout=50, allowed_updates=json.dumps(["message"]))
            delay = 5
            for update in resp.get("result", []):
                offset = update["update_id"] + 1
                state_set(conn, "offset", offset)
                if "message" in update:
                    try:
                        handle_message(conn, update["message"])
                    except Exception as exc:  # noqa: BLE001
                        # сбой отправки не должен останавливать опрос
                        print(f"handle error ({type(exc).__name__}): {exc}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"polling error ({type(exc).__name__}): {exc}", flush=True)
            time.sleep(delay + random.uniform(0, delay / 2))
            delay = min(delay * 2, 60)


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
    broken = []
    for q in questions:
        problems = []
        if not q.get("question") or not q.get("answer"):
            problems.append("пустой вопрос или ответ")
        if "..." in q["answer"]:
            problems.append("многоточие в ответе")
        if q["answer"].count('"') % 2:
            problems.append("непарная кавычка в ответе")
        if re.search(r"Ведущему|Чтецу", q["question"]):
            problems.append("ремарка ведущему в тексте вопроса")
        if not is_correct(q["answer"], q):
            problems.append("ответ не принимается сверкой")
        if problems:
            broken.append((q["id"], ", ".join(problems)))
    if broken:
        for qid, problems in broken:
            print("FAIL,", qid, "—", problems)
        ok = False
    print("selftest:", "OK" if ok else "ОШИБКИ")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    elif "--set-commands" in sys.argv:
        # обновить меню команд в Telegram: python3 bot.py --set-commands
        if not TOKEN:
            raise SystemExit("Нет токена: нужен QUIZBOT_TOKEN")
        register_commands()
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