#!/usr/bin/env python3
"""Квиз-бот для группового чата «Лампочки Ильича».

Логика: по расписанию бот публикует вопрос ЧГК-формата, участники отвечают на него
реплаем, бот сверяет ответ с ответом и алиасами. Первый верный ответ — поздравление
и сразу следующий вопрос. Если никто не угадал — по таймауту бот показывает
ответ. Ведётся счёт за сегодня (/top).

Запуск: python3 bot.py            (обычный режим, long polling)
        python3 bot.py --ask      (отправить один вопрос в группу)
Тесты:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import os
import random
import signal
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import matching
from packs import PackStore
from questions import QuestionBase

BASE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("QUIZBOT_DB") or (BASE / "quizbot.db"))
PACKS_DIR = Path(os.environ.get("QUIZBOT_PACKS") or (BASE / "packs"))
DEFAULT_PACK = 0          # основная база — обычный пак с номером 0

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


def hhmm(minutes: int) -> str:
    """Время в минутах от полуночи → «10:00»."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def window_text() -> str:
    """Окно рассылки для сообщений в чат — «10:00–20:30»."""
    return f"{hhmm(DAY_START)}–{hhmm(DAY_END)}"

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
            winner_name TEXT,
            pack INTEGER NOT NULL DEFAULT 0,
            thread INTEGER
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
    # аддитивный апгрейд: старые базы получают колонку пака на месте
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(rounds)")}
    if "pack" not in columns:
        conn.execute("ALTER TABLE rounds ADD COLUMN pack INTEGER")
    if "thread" not in columns:
        conn.execute("ALTER TABLE rounds ADD COLUMN thread INTEGER")
    migrate_null_pack(conn)
    conn.commit()
    return conn


def migrate_null_pack(conn) -> None:
    """Бывшая встроенная база (pack=NULL) — это пак 0; колонка становится NOT NULL.

    В state «pack» хранится JSON-ом, поэтому NULL там — это строка 'null':
    заменяем её на '0'. В rounds старую колонку без NOT NULL пересобираем
    (SQLite не умеет ALTER COLUMN), иначе ограничение не появится.
    """
    conn.execute("UPDATE state SET value='0' WHERE key='pack' AND value='null'")
    conn.execute("UPDATE rounds SET pack=? WHERE pack IS NULL", (DEFAULT_PACK,))
    info = {row["name"]: row for row in conn.execute("PRAGMA table_info(rounds)")}
    if info.get("pack") is not None and not info["pack"]["notnull"]:
        conn.executescript(
            """
            ALTER TABLE rounds RENAME TO rounds_old;
            CREATE TABLE rounds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                qid TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER,
                started_at REAL NOT NULL,
                deadline REAL,
                closed INTEGER DEFAULT 0,
                winner_id INTEGER,
                winner_name TEXT,
                pack INTEGER NOT NULL DEFAULT 0,
                thread INTEGER
            );
            INSERT INTO rounds(id, qid, chat_id, message_id, started_at, deadline, closed,
                               winner_id, winner_name, pack, thread)
                SELECT id, qid, chat_id, message_id, started_at, deadline, closed,
                       winner_id, winner_name, COALESCE(pack, 0), thread FROM rounds_old;
            DROP TABLE rounds_old;
            """
        )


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


def standings(conn, day: str) -> list[str]:
    """Топ дня готовыми строками «1. Вася — 2»; без очков в таблицу не попадают."""
    rows = conn.execute(
        "SELECT name, points FROM daily WHERE day=? AND points > 0 "
        "ORDER BY points DESC, correct DESC LIMIT 10",
        (day,),
    ).fetchall()
    return [f"{i}. {r['name']} — {r['points']}" for i, r in enumerate(rows, 1)]


def plural_points(points: int) -> str:
    """«1 очко», «2 очка», «5 очков» — для реплик в чат."""
    n = abs(int(points))
    if n % 10 == 1 and n % 100 != 11:
        word = "очко"
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        word = "очка"
    else:
        word = "очков"
    return f"{n} {word}"


def score_line(conn, uid) -> str:
    """Реплика о счёте игрока: сколько у него очков и сколько до первого места."""
    today = ensure_day(conn)
    row = conn.execute("SELECT points FROM daily WHERE day=? AND user_id=?",
                       (today, uid)).fetchone()
    mine = row["points"] if row else 0
    best = conn.execute("SELECT MAX(points) AS best FROM daily WHERE day=?",
                        (today,)).fetchone()["best"] or 0
    if mine >= best:
        return f"У вас {plural_points(mine)}, вы на первом месте."
    return f"У вас {plural_points(mine)}, до первого места {plural_points(best - mine)}."


def send_day_summary(conn, now: datetime | None = None) -> bool:
    """Итоги дня в чат — один раз за день. Возвращает, отправлены ли они сейчас."""
    today = day_key(now)
    if state_get(conn, "summary_sent") == today:
        return False
    lines = standings(conn, today)
    if lines:
        send_to(conn, "🏁 Итоги дня:\n\n" + "\n".join(lines))
    else:
        send_to(conn, "🏁 Итоги дня: сегодня никто не ответил.")
    state_set(conn, "summary_sent", today)
    return True


# ---- сопоставление ответов -------------------------------------------------

def is_correct(answer_text: str, question: dict) -> bool:
    """Сверка ответа с порогом схожести из настроек."""
    return matching.is_correct(answer_text, question, fuzzy=FUZZY)


# ---- Telegram --------------------------------------------------------------

def api(method: str, **params):
    token = TOKEN
    if not token:
        raise RuntimeError("QUIZBOT_TOKEN не задан")
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def selected_topic(conn) -> int | None:
    """Тема форума для сообщений бота; None — общий чат."""
    topic = state_get(conn, "topic")
    return int(topic) if topic is not None else None


def send(text: str, reply_to: int | None = None, thread: int | None = None,
         chat_id: int | None = None) -> dict:
    params = {"chat_id": chat_id or CHAT_ID, "text": text, "disable_web_page_preview": "true"}
    if thread:
        params["message_thread_id"] = thread
    if reply_to:
        params["reply_to_message_id"] = reply_to
        params["allow_sending_without_reply"] = "true"
    return api("sendMessage", **params)


def send_to(conn, text: str, reply_to: int | None = None) -> dict:
    """Отправка в выбранную тему форума (или в общий чат)."""
    return send(text, reply_to=reply_to, thread=selected_topic(conn))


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

_pack_store = PackStore(PACKS_DIR)


def selected_pack(conn) -> int:
    """Выбранный админом пак; по умолчанию — основная база (пак 0)."""
    pack_id = state_get(conn, "pack")
    return int(pack_id) if pack_id is not None else DEFAULT_PACK


def exhausted_pack(conn) -> int | None:
    """Пак, в котором закончились вопросы; None — такой паузы нет."""
    pack_id = state_get(conn, "pack_exhausted")
    return int(pack_id) if pack_id is not None else None


def pack_base(pack_id: int) -> QuestionBase | None:
    """База пака по номеру (0 — основная база)."""
    return _pack_store.get(pack_id)


def question_for_round(row) -> dict | None:
    """Вопрос раунда ищем в его паке."""
    base = pack_base(row["pack"])
    return base.get(row["qid"]) if base is not None else None


def question_suffix(question: dict) -> str:
    """Комментарий и автор вопроса — то, что дописывается после ответа."""
    parts = [question["comment"]] if question.get("comment") else []
    if question.get("author"):
        parts.append(f"Автор: {question['author']}")
    return "".join(f"\n\n{part}" for part in parts)


def pick_question(conn) -> dict | None:
    """Следующий вопрос выбранного пака; вопросы в паке не повторяются."""
    base = pack_base(selected_pack(conn))
    if base is None:
        return None
    return base.pick(set(state_get(conn, "used", [])))


def pack_title(pack_id: int) -> str:
    """Название пака для сообщений; номер, если файл уже пропал."""
    for pack in _pack_store.list():
        if pack["id"] == pack_id:
            return pack["title"]
    return str(pack_id)


def admin_mentions() -> str:
    """Упоминания админов чата одной строкой; пусто — если API не ответил."""
    try:
        result = api("getChatAdministrators", chat_id=CHAT_ID).get("result") or []
    except Exception:  # noqa: BLE001
        return ""
    names = []
    for item in result:
        user = item.get("user") or {}
        if user.get("is_bot") or not user.get("username"):
            continue
        names.append("@" + user["username"])
    return " ".join(names)


def note_pack_exhausted(conn, pack_id: int) -> None:
    """Пак кончился: один раз предупредить админов и встать на паузу."""
    if exhausted_pack(conn) == pack_id:
        return
    state_set(conn, "pack_exhausted", pack_id)
    mentions = admin_mentions()
    who = f"{mentions}, " if mentions else "Администраторы, "
    send_to(conn, f"⚠️ {who}в паке «{pack_title(pack_id)}» ({pack_id}) "
                  "закончились вопросы — поставил бота на паузу.\n"
                  f"Выберите новый пак: /pack <номер> или сбросьте этот: /reset_pack {pack_id}.")


def active_round(conn):
    return conn.execute("SELECT * FROM rounds WHERE closed=0 ORDER BY id DESC LIMIT 1").fetchone()


# Раунд закрывается и задаётся из двух потоков: опроса и планировщика. Блокировка
# нужна, чтобы планировщик не увидел «открытого раунда нет» между закрытием раунда
# и сообщением о верном ответе и не задал следующий вопрос раньше поздравления.
# Reentrant: ask_question зовётся из уже заблокированного участка accept_answer.
ASK_LOCK = threading.RLock()


def ask_question(conn) -> bool:
    """Задать следующий вопрос, если другого открытого нет. Возвращает, задан ли он."""
    # опрос и планировщик работают в разных потоках: без блокировки оба могут
    # увидеть «открытых раундов нет» и задать два вопроса подряд
    with ASK_LOCK:
        if active_round(conn):
            return False
        pack_id = selected_pack(conn)
        if _pack_store.get(pack_id) is None:
            state_set(conn, "pack", DEFAULT_PACK)   # файл пака пропал — основная база
            pack_id = DEFAULT_PACK
        question = pick_question(conn)
        if not question:
            note_pack_exhausted(conn, pack_id)
            return False
        text = f"❓ Викторина\n\n{question['question']}\n\n{ANSWER_HINT}"
        thread = selected_topic(conn)
        sent = send(text, thread=thread)
        message_id = sent.get("result", {}).get("message_id")
        used = set(state_get(conn, "used", []))
        state_set(conn, "used", sorted(used | {question["id"]}))
        now = time.time()
        conn.execute(
            "INSERT INTO rounds(qid, chat_id, message_id, started_at, deadline, pack, thread) "
            "VALUES(?,?,?,?,?,?,?)",
            (question["id"], CHAT_ID, message_id, now, now + ANSWER_WINDOW, pack_id, thread),
        )
        conn.commit()
        print(f"[{datetime.now(TZ_UFA):%H:%M}] вопрос {question['id']} отправлен (msg {message_id})",
              flush=True)
        return True


def mark_reaction(conn) -> None:
    """Ответ или команда: серия молчаливых вопросов прервана."""
    state_set(conn, "silent_rounds", 0)
    row = active_round(conn)
    if row:
        state_set(conn, "reacted_round", row["id"])


def note_closed_round(conn, row) -> None:
    """Посчитать раунд без реакции; третий подряд ставит бота на паузу."""
    if state_get(conn, "reacted_round") == row["id"]:
        state_set(conn, "silent_rounds", 0)
        return
    silent = int(state_get(conn, "silent_rounds", 0)) + 1
    state_set(conn, "silent_rounds", silent)
    if silent < SILENT_ROUNDS_LIMIT or auto_paused(conn):
        return
    state_set(conn, "silent_rounds", 0)
    state_set(conn, "auto_paused", True)
    send_to(conn, AUTO_PAUSE_TEXT)


def close_round(conn, row, reveal: bool = True, intro: str = "Ответ:") -> bool:
    """Закрыть раунд. Возвращает False, если его уже закрыл другой поток."""
    question = question_for_round(row)
    closed = conn.execute("UPDATE rounds SET closed=1 WHERE id=? AND closed=0", (row["id"],)).rowcount
    conn.commit()
    if not closed:
        return False
    if question and reveal:
        send(f"{intro} {question['answer']}.{question_suffix(question)}",
             reply_to=row["message_id"], thread=row["thread"])
    note_closed_round(conn, row)
    return True


# ---- обработка сообщений ---------------------------------------------------

_last_answer_ts: dict[int, float] = {}


# ---- состояние бота и админские команды ------------------------------------

def is_stopped(conn) -> bool:
    return bool(state_get(conn, "stopped", False))


def auto_paused(conn) -> bool:
    """Авто-пауза после серии молчаливых вопросов; снимается /resume."""
    return bool(state_get(conn, "auto_paused", False))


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
    """Админ группы: статус creator/administrator в самом чате."""
    uid = (msg.get("from") or {}).get("id")
    if not uid:
        return False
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
        send_to(conn, note)
    return bool(row)


def maybe_ask(conn) -> bool:
    """Задать вопрос, если бот не остановлен/на паузе и окно открыто."""
    if is_stopped(conn) or paused_until(conn) or exhausted_pack(conn) or auto_paused(conn):
        return False
    if active_round(conn):
        return False
    if not can_ask(datetime.now(TZ_UFA)):
        send_to(conn, f"Сейчас вопросов нет: окно {window_text()} по Уфе.")
        return False
    return ask_question(conn)


NEXT_VOTES_REQUIRED = 3
SILENT_ROUNDS_LIMIT = 3
AUTO_PAUSE_TEXT = (
    f"😴 {SILENT_ROUNDS_LIMIT} вопроса подряд прошли без ответов и команд — "
    "приостанавливаю работу, чтобы не спрашивать в пустоту.\n"
    "Чтобы продолжить, любой участник может отправить /resume."
)


def skip_question(conn) -> None:
    """Закрыть текущий вопрос с показом ответа и задать другой."""
    now_dt = datetime.now(TZ_UFA)
    if auto_paused(conn):
        send_to(conn, "Игра на паузе после серии молчаливых вопросов — возобновить: /resume.")
        return
    if is_stopped(conn) or paused_until(conn) or not can_ask(now_dt):
        send_to(conn, f"Сейчас вопросов нет: окно {window_text()} по Уфе.")
        return
    row = active_round(conn)
    if row and time.time() - row["started_at"] < 10:
        send_to(conn, "Вопрос только что задан — попробуй через несколько секунд.")
        return
    # закрытый раунд виден планировщику сразу, поэтому держим ASK_LOCK до конца
    # отправки: ответ на пропущенный вопрос должен уйти в чат раньше нового
    with ASK_LOCK:
        if row:
            close_round(conn, row, intro="Хорошо, пропустим этот вопрос. Ответ был")
        ask_question(conn)


def next_votes(conn, round_id: int) -> set[int]:
    """Голоса за смену вопроса; голоса прошлых раундов не в счёт."""
    stored = state_get(conn, "next_votes") or {}
    if stored.get("round") != round_id:
        return set()
    return set(stored.get("users") or [])


def add_next_vote(conn, round_id: int, uid: int) -> int:
    users = next_votes(conn, round_id) | {uid}
    state_set(conn, "next_votes", {"round": round_id, "users": sorted(users)})
    return len(users)


def handle_next_command(conn, msg: dict) -> None:
    """Админ меняет вопрос сразу; остальным нужно несколько разных голосов."""
    if is_chat_admin(msg):
        skip_question(conn)
        return
    row = active_round(conn)
    uid = (msg.get("from") or {}).get("id")
    if not row or not uid:
        return
    before = next_votes(conn, row["id"])
    votes = add_next_vote(conn, row["id"], uid)
    if votes >= NEXT_VOTES_REQUIRED:
        skip_question(conn)
    elif uid not in before:
        send_to(conn, f"🔄 Голос за смену вопроса: {votes} из {NEXT_VOTES_REQUIRED}.")


HELP_TEXT = (
    "Я задаю вопросы из базы ЧГК. Отвечайте ответом на сообщение с вопросом, "
    "другие сообщения я не считаю (опечатки прощаю). За верный ответ +1.\n\n"
    "/top — счёт за сегодня\n"
    "/help — эта справка\n"
    f"/next — сменить вопрос: админу сразу, остальным — {NEXT_VOTES_REQUIRED} голоса\n"
    "/resume — возобновить игру после паузы\n\n"
    "Команды админов группы:\n"
    "/pause — пауза до завтрашнего утра\n"
    "/stop — остановить бота\n"
    "/start — запустить снова\n"
    "/pack — паки с оставшимися вопросами, выбор — /pack <номер>\n"
    "/reset_pack <номер> — сбросить историю вопросов пака\n"
    "/pack finished — пройденные паки\n"
    "/topic — писать в эту тему (для форумов)"
)

ADMIN_COMMANDS = [
    {"command": "top", "description": "Счёт за сегодня"},
    {"command": "help", "description": "Справка"},
    {"command": "next", "description": f"Сменить вопрос ({NEXT_VOTES_REQUIRED} голоса или админ)"},
    {"command": "pause", "description": "Пауза до завтрашнего утра"},
    {"command": "resume", "description": "Снять паузу"},
    {"command": "stop", "description": "Остановить бота"},
    {"command": "start", "description": "Запустить бота снова"},
    {"command": "pack", "description": "Паки с оставшимися вопросами и выбор пака"},
    {"command": "reset_pack", "description": "Сбросить историю вопросов пака"},
    {"command": "topic", "description": "Писать вопросы в эту тему"},
]
PUBLIC_COMMANDS = [
    {"command": "top", "description": "Счёт за сегодня"},
    {"command": "help", "description": "Справка"},
    {"command": "next", "description": f"Сменить вопрос ({NEXT_VOTES_REQUIRED} голоса или админ)"},
    {"command": "resume", "description": "Возобновить игру после паузы"},
]


def register_commands() -> None:
    """Меню команд: публичный набор — всем, полный — админам группы."""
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

    command = text.casefold().split()[0].split("@")[0] if text.startswith("/") else ""
    if command == "/topic":            # тему назначают из любой темы
        handle_topic_command(conn, msg)
        return
    # в форуме бот живёт в одной теме: чужие сообщения не обрабатываем
    if (msg.get("message_thread_id") or None) != selected_topic(conn):
        return

    if text.startswith("/"):
        handle_command(conn, msg, text)
    else:
        handle_answer(conn, msg, text)


def handle_topic_command(conn, msg: dict) -> None:
    """Запомнить тему, из которой вызвали /topic; из общего чата — сбросить."""
    if not is_chat_admin(msg):
        return
    mark_reaction(conn)                # команда — тоже реакция на вопрос
    thread = msg.get("message_thread_id") or None
    state_set(conn, "topic", thread)
    where = "общем чате" if thread is None else f"этой теме (thread {thread})"
    send(f"📍 Дальше пишу в {where}.", thread=thread)


def handle_command(conn, msg: dict, text: str) -> None:
    """Команды в чате: /top, /help и /resume — всем, остальные — админам группы."""
    command = text.casefold().split()[0].split("@")[0]
    mark_reaction(conn)                # команда — тоже реакция на вопрос

    if command in ("/top", "/rating", "/счет", "/счёт"):
        send_standings(conn)
        return

    if command == "/resume":
        handle_resume_command(conn)
        return

    if command in ("/stop", "/pause", "/start"):
        handle_admin_command(conn, msg, command)
        return

    if command in ("/next", "/дальше"):
        handle_next_command(conn, msg)
        return

    if command == "/pack":
        handle_pack_command(conn, msg, text)
        return

    if command == "/reset_pack":
        handle_reset_pack_command(conn, msg, text)
        return

    if command in ("/help", "/start"):
        send_to(conn, HELP_TEXT)


def send_standings(conn) -> None:
    """Счёт за сегодня: таблица счёта живёт один день."""
    lines = standings(conn, ensure_day(conn))
    if not lines:
        send_to(conn, "Пока никто не набрал очков.")
        return
    send_to(conn, "🏆 Счёт за сегодня:\n\n" + "\n".join(lines))


def handle_resume_command(conn) -> None:
    """Возобновить игру: доступно всем, снимает /pause и авто-паузу."""
    if is_stopped(conn):
        send_to(conn, "Бот остановлен — сначала /start.")
        return
    pack_id = exhausted_pack(conn)
    was_paused = paused_until(conn) or auto_paused(conn)
    if not was_paused and pack_id is None:
        send_to(conn, "Игра и так идёт.")
        return
    state_set(conn, "paused_until", None)
    state_set(conn, "auto_paused", False)
    state_set(conn, "silent_rounds", 0)
    if pack_id is not None:
        send_to(conn, f"В паке {pack_id} закончились вопросы — выберите новый /pack "
                      f"или сбросьте /reset_pack {pack_id}.")
        return
    send_to(conn, "▶️ Игра продолжается.")
    maybe_ask(conn)


def handle_admin_command(conn, msg: dict, command: str) -> None:
    if not is_chat_admin(msg):
        if command in ("/stop", "/pause"):
            send_to(conn, "Это команда админов группы.")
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

    if command == "/start":
        state_set(conn, "stopped", False)
        state_set(conn, "paused_until", None)
        state_set(conn, "auto_paused", False)
        state_set(conn, "silent_rounds", 0)
        if not maybe_ask(conn):
            pack_id = exhausted_pack(conn)
            if pack_id is not None:
                send_to(conn, f"▶️ Запущен, но в паке {pack_id} закончились вопросы — "
                              f"выберите новый /pack или сбросьте /reset_pack {pack_id}.")
            else:
                send_to(conn, f"▶️ Запущен. Вопросы — в окне {window_text()}.")


PACK_LIST_LIMIT = 40


def pack_list_text(packs: list[dict], current: int,
                   remaining: dict[int, int] | None = None,
                   finished: bool = False) -> str:
    """Список паков для чата: номер, название, сложность, сколько ещё не задано.

    По умолчанию — только паки, где остались непоказанные вопросы; finished=True —
    только «пройденные» (все вопросы уже задавались).
    """
    if not packs:
        return (f"Паков нет. Положите файлы <id>.json в {PACKS_DIR} "
                "и выберите пак командой /pack <номер>.")
    remaining = remaining or {}
    shown = [p for p in packs
             if (remaining.get(p["id"], p["count"]) == 0) == finished]
    if not shown:
        return ("Все паки пройдены — непоказанных вопросов не осталось."
                if not finished else "Пройденных паков пока нет.")
    lines = ["📦 Пройденные паки:" if finished else "📦 Паки вопросов:"]
    for pack in shown[:PACK_LIST_LIMIT]:
        truedl = "—" if pack["truedl"] is None else f"{pack['truedl']:.1f}"
        left = remaining.get(pack["id"], pack["count"])
        mark = " ← выбран" if pack["id"] == current else ""
        lines.append(f"{pack['id']} · {pack['title']} · {pack['difficulty']} "
                     f"(TrueDL {truedl}) · {pack['count']} вопр. · осталось {left}{mark}")
    if len(shown) > PACK_LIST_LIMIT:
        lines.append(f"…и ещё {len(shown) - PACK_LIST_LIMIT}")
    if finished:
        lines.append("Вернуть пак в работу: /reset_pack <номер>.")
    else:
        lines.append("Выбрать: /pack <номер>. Пройденные паки: /pack finished.")
    return "\n".join(lines)


def handle_pack_command(conn, msg: dict, text: str) -> None:
    """Паки: /pack — список, /pack <id> — выбрать (0 — основная база)."""
    if not is_chat_admin(msg):
        return
    args = text.split()[1:]
    if not args:
        used = set(state_get(conn, "used", []))
        send_to(conn, pack_list_text(_pack_store.list(), selected_pack(conn),
                                     _pack_store.remaining(used)))
        return

    target = args[0].casefold()
    if target == "finished":
        used = set(state_get(conn, "used", []))
        send_to(conn, pack_list_text(_pack_store.list(), selected_pack(conn),
                                     _pack_store.remaining(used), finished=True))
        return
    if not target.isdigit():
        send_to(conn, "Выберите пак: /pack <номер>.")
        return
    pack_id = int(target)
    if _pack_store.get(pack_id) is None:
        send_to(conn, f"Пак {pack_id} не найден в {PACKS_DIR}.")
        return

    was_exhausted = exhausted_pack(conn)
    if was_exhausted is not None and was_exhausted != pack_id:
        state_set(conn, "pack_exhausted", None)
    state_set(conn, "pack", pack_id)
    row = active_round(conn)
    if row:
        close_round(conn, row)                 # переключение сразу: старый закрываем
    if exhausted_pack(conn) == pack_id:
        base = _pack_store.get(pack_id)
        used = set(state_get(conn, "used", []))
        if base is not None and base.pick(used):
            state_set(conn, "pack_exhausted", None)   # в файле появились новые вопросы
        else:
            send_to(conn, f"В паке {pack_id} закончились вопросы — выберите другой "
                          f"или сбросьте историю: /reset_pack {pack_id}.")
            return
    where = "основной базы" if pack_id == DEFAULT_PACK else f"пака {pack_id}"
    if (is_stopped(conn) or paused_until(conn) or auto_paused(conn)
            or not can_ask(datetime.now(TZ_UFA))):
        hint = " Игра на паузе — возобновить: /resume." if auto_paused(conn) else ""
        send_to(conn, f"Дальше буду задавать вопросы из {where}.{hint}")
        return
    if not ask_question(conn):
        send_to(conn, f"Переключился на вопросы из {where}, но сейчас вопрос не задан.")


def handle_reset_pack_command(conn, msg: dict, text: str) -> None:
    """Сбросить историю вопросов пака: /reset_pack <номер> (0 — основная база)."""
    if not is_chat_admin(msg):
        return
    args = text.split()[1:]
    if not args or not args[0].isdigit():
        send_to(conn, "Сбросить историю пака: /reset_pack <номер>.")
        return

    pack_id = int(args[0])
    base = _pack_store.get(pack_id)
    if base is None:
        send_to(conn, f"Пак {pack_id} не найден в {PACKS_DIR}.")
        return

    used = set(state_get(conn, "used", []))
    ids = {question["id"] for question in base.questions}
    removed = used & ids
    state_set(conn, "used", sorted(used - ids))
    if exhausted_pack(conn) == pack_id:
        state_set(conn, "pack_exhausted", None)
    if removed:
        send_to(conn, f"🧹 Пак {pack_id}: {len(removed)} вопросов снова доступны.")
    else:
        send_to(conn, f"🧹 Пак {pack_id}: история и так была пуста.")
    if selected_pack(conn) == pack_id and not exhausted_pack(conn):
        maybe_ask(conn)


def handle_answer(conn, msg: dict, text: str) -> None:
    """Ответ засчитывается только реплаем на сообщение с текущим вопросом."""
    row = active_round(conn)
    if not row:
        return

    reply_to = (msg.get("reply_to_message") or {}).get("message_id")
    if row["message_id"] is None or reply_to != row["message_id"]:
        return

    mark_reaction(conn)                # попытка ответа — реакция, даже неверная

    user = msg.get("from") or {}
    uid = user.get("id")
    now = time.time()
    if now - _last_answer_ts.get(uid, 0) < 2:
        return
    _last_answer_ts[uid] = now

    question = question_for_round(row)
    if not question:
        return

    if is_correct(text, question):
        accept_answer(conn, msg, row, question)
    else:
        reject_answer(conn, msg, row)


def accept_answer(conn, msg: dict, row, question: dict) -> None:
    """Верный ответ: закрыть раунд, начислить очко и сразу задать следующий вопрос."""
    uid = (msg.get("from") or {}).get("id")
    name = display_name(msg)
    # закрытый раунд виден планировщику сразу, поэтому держим ASK_LOCK до конца
    # отправки: поздравление должно уйти в чат раньше следующего вопроса
    with ASK_LOCK:
        closed = conn.execute(
            "UPDATE rounds SET closed=1, winner_id=?, winner_name=? WHERE id=? AND closed=0",
            (uid, name, row["id"]),
        ).rowcount
        if not closed:                # раунд уже закрыт: ответ опоздал
            return
        today = ensure_day(conn)
        conn.execute(
            "INSERT INTO daily(day, user_id, name, points, correct) VALUES(?,?,?,1,1) "
            "ON CONFLICT(day, user_id) DO UPDATE SET points=points+1, correct=correct+1, "
            "name=excluded.name",
            (today, uid, name),
        )
        conn.commit()
        note_closed_round(conn, row)
        score = score_line(conn, uid)
        comment = question_suffix(question)
        send(f"✅ Верно, {name}! Ответ: {question['answer']}. +1 очко.\n{score}{comment}",
             reply_to=msg.get("message_id"), thread=row["thread"])
        now_dt = datetime.now(TZ_UFA)
        if is_stopped(conn) or paused_until(conn) or exhausted_pack(conn) or auto_paused(conn):
            return                               # бот на паузе — новый не задаём
        if can_ask(now_dt):
            ask_question(conn)                   # сразу следующий вопрос
            return
        if in_day(now_dt):
            send_to(conn, "На сегодня последний вопрос закрыт — продолжим завтра в "
                          f"{hhmm(DAY_START)}.")
        else:
            send_to(conn, f"Вопросов на сегодня больше нет — продолжим завтра в "
                          f"{hhmm(DAY_START)}.")
        send_day_summary(conn, now_dt)           # итоги дня


def reject_answer(conn, msg: dict, row) -> None:
    """Неверный ответ: посчитать его и сказать, сколько осталось до закрытия."""
    uid = (msg.get("from") or {}).get("id")
    name = display_name(msg)
    today = ensure_day(conn)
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
         reply_to=msg.get("message_id"), thread=row["thread"])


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
        if not auto_paused(conn):
            send_to(conn, "▶️ Пауза закончилась — продолжаю задавать вопросы.")

    if is_stopped(conn) or paused_until(conn) or exhausted_pack(conn) or auto_paused(conn):
        return "frozen"

    # та же гонка, что и в ответе: закрытый раунд виден потоку опроса сразу,
    # поэтому показ ответа и следующий вопрос идут под одним ASK_LOCK
    with ASK_LOCK:
        row = active_round(conn)
        if row and row["deadline"] is not None and time.time() > row["deadline"]:
            close_round(conn, row)          # показать ответ
            row = None
            action = "reveal"
        else:
            action = "idle"

        if row is None and auto_paused(conn) and action == "reveal":
            action = "auto-pause"           # третий молчаливый раунд подряд
        if row is None and can_ask(now) and not auto_paused(conn):
            ask_question(conn)              # сразу следующий вопрос
            action = "reveal+ask" if action == "reveal" else "ask"
        elif row is None and in_day(now) and not can_ask(now):
            if send_day_summary(conn, now):  # вопросы на сегодня кончились
                action = "summary"
    return action


def scheduler(conn) -> None:
    print(f"планировщик запущен: вопросы с {hhmm(DAY_START)} "
          f"до {hhmm(DAY_END)}, окно ответа {ANSWER_WINDOW // 60} мин", flush=True)
    while True:
        try:
            action = tick(conn, datetime.now(TZ_UFA))
            if action != "idle":
                print(f"[{datetime.now(TZ_UFA):%H:%M}] {action}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print("scheduler error:", exc, flush=True)
        time.sleep(15)


# ---- основной цикл ---------------------------------------------------------

def terminate(signum, frame) -> None:
    """Выйти по SIGTERM/SIGINT сразу.

    В контейнере бот — PID 1, а ядро игнорирует сигналы с действием по умолчанию
    для init, поэтому без обработчика `podman stop` ждёт таймаут и бьёт SIGKILL.
    """
    print(f"остановка: сигнал {signum}", flush=True)
    sys.exit(0)


def install_signal_handlers() -> None:
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)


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


if __name__ == "__main__":
    if "--set-commands" in sys.argv:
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
    elif len(sys.argv) > 1:
        raise SystemExit("флаги: --ask, --set-commands; "
                         "тесты: python3 -m unittest discover -s tests")
    else:
        install_signal_handlers()
        run()