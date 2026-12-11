"""Тесты quizbot: python3 -m unittest discover -s tests -v

Сеть не используется: транспорт (send/api) подменяется, база — SQLite в памяти.
"""
import itertools
import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402

CHAT = -100123


class MatchingTest(unittest.TestCase):
    """Сверка ответа: опечатки и лишние слова прощаются, чужие ответы — нет."""

    sample = {
        "id": "t1",
        "question": "Какая страна вытянута вдоль Анд и имеет пустыню Атакама?",
        "answer": "Чили",
        "aliases": ["Республика Чили"],
    }

    def test_accepts_reasonable_answers(self):
        for text in ["Чили", "чили", "ЧИЛИ!", "это чили", "чилли", "республика чили", "Чили."]:
            with self.subTest(text=text):
                self.assertTrue(bot.is_correct(text, self.sample))

    def test_rejects_wrong_answers(self):
        for text in ["Перу", "Аргентина", "", "чи", "бразилия"]:
            with self.subTest(text=text):
                self.assertFalse(bot.is_correct(text, self.sample))

    def test_accepts_cyrillic_for_latin_answer(self):
        latin = {"id": "t2", "question": "?", "answer": "Tabula Rasa", "aliases": []}
        for text in ["Табула Раса", "табула раса", "Tabula Rasa", "tabula rasa"]:
            with self.subTest(text=text):
                self.assertTrue(bot.is_correct(text, latin))
        self.assertFalse(bot.is_correct("Чистая доска", latin))

    def test_accepts_cyrillic_for_latin_name(self):
        abba = {"id": "t3", "question": "?", "answer": "ABBA", "aliases": []}
        for text in ["Абба", "абба", "Abba"]:
            with self.subTest(text=text):
                self.assertTrue(bot.is_correct(text, abba))
        self.assertFalse(bot.is_correct("Boney M", abba))

    def test_accepts_latin_for_cyrillic_answer(self):
        mks = {"id": "t4", "question": "?", "answer": "МКС", "aliases": []}
        self.assertTrue(bot.is_correct("MKS", mks))
        self.assertFalse(bot.is_correct("NASA", mks))


class QuestionBaseTest(unittest.TestCase):
    """Инварианты базы вопросов."""

    def test_base_is_consistent(self):
        questions = bot.question_base().questions
        self.assertGreater(len(questions), 0)
        for q in questions:
            with self.subTest(qid=q["id"]):
                self.assertTrue(q.get("question"), "пустой вопрос")
                self.assertTrue(q.get("answer"), "пустой ответ")
                self.assertNotIn("...", q["answer"], "многоточие в ответе")
                self.assertEqual(0, q["answer"].count('"') % 2, "непарная кавычка в ответе")
                self.assertIsNone(
                    __import__("re").search(r"Ведущему|Чтецу", q["question"]),
                    "ремарка ведущему в тексте вопроса",
                )
                self.assertTrue(bot.is_correct(q["answer"], q), "ответ не принимается сверкой")


class BotTest(unittest.TestCase):
    """Общая обвязка: база в памяти, отправка в список."""

    def setUp(self):
        self._saved = {name: getattr(bot, name) for name in
                       ("send", "api", "DB_PATH", "can_ask", "in_day", "is_chat_admin", "CHAT_ID")}
        self.sent = []
        bot.send = self._fake_send
        bot.DB_PATH = ":memory:"
        bot.CHAT_ID = CHAT
        bot.can_ask = lambda now: True
        bot.in_day = lambda now: True
        bot.is_chat_admin = lambda msg: True
        bot._last_answer_ts.clear()
        self.conn = bot.db()

    def tearDown(self):
        self.conn.close()
        for name, value in self._saved.items():
            setattr(bot, name, value)

    def _fake_send(self, text, reply_to=None, chat_id=None):
        self.sent.append(text)
        return {"result": {"message_id": len(self.sent)}}

    # ---- вспомогательное ---------------------------------------------------

    def ask(self):
        """Задать вопрос и вернуть (открытый раунд, вопрос из базы)."""
        self.assertTrue(bot.ask_question(self.conn))
        row = bot.active_round(self.conn)
        question = bot.question_base().get(row["qid"])
        return row, question

    def message(self, text, reply_to=None, uid=1, name="игрок"):
        msg = {"chat": {"id": CHAT}, "from": {"id": uid, "username": name},
               "text": text, "message_id": 100 + uid}
        if reply_to is not None:
            msg["reply_to_message"] = {"message_id": reply_to}
        return msg

    def reply(self, text, row, uid=1, name="игрок"):
        bot._last_answer_ts.clear()
        bot.handle_message(self.conn, self.message(text, reply_to=row["message_id"],
                                                   uid=uid, name=name))

    def daily(self, uid):
        return self.conn.execute("SELECT * FROM daily WHERE user_id=?", (uid,)).fetchone()

    def questions_sent(self):
        return [s for s in self.sent if s.startswith("❓")]


class ReplyGateTest(BotTest):
    """Ответом считается только реплай на сообщение с вопросом."""

    def test_plain_message_is_ignored(self):
        _, question = self.ask()
        self.sent.clear()
        bot._last_answer_ts.clear()
        bot.handle_message(self.conn, self.message(question["answer"]))
        self.assertEqual([], self.sent)
        self.assertIsNone(self.daily(1))

    def test_reply_to_other_message_is_ignored(self):
        row, question = self.ask()
        self.sent.clear()
        self.reply(question["answer"], {"message_id": row["message_id"] + 999})
        self.assertEqual([], self.sent)
        self.assertIsNone(self.daily(1))

    def test_wrong_reply_reports_time_left(self):
        row, _ = self.ask()
        self.sent.clear()
        self.reply("совершенно неверный ответ", row)
        self.assertTrue(self.sent[0].startswith("❌ Неверно"))
        self.assertIn("осталось", self.sent[0])
        self.assertIn("30 мин", self.sent[0])
        self.assertEqual(1, self.daily(1)["wrong"])
        self.assertEqual(0, self.daily(1)["points"])

    def test_correct_reply_scores_and_asks_next(self):
        row, question = self.ask()
        self.sent.clear()
        self.reply(question["answer"], row)
        self.assertEqual(1, self.daily(1)["points"])
        closed = self.conn.execute("SELECT closed, winner_id FROM rounds WHERE id=?",
                                   (row["id"],)).fetchone()
        self.assertEqual(1, closed["closed"])
        self.assertEqual(1, closed["winner_id"])
        self.assertEqual(1, len(self.questions_sent()), "следующий вопрос не задан")

    def test_second_correct_answer_scores_nothing(self):
        row, question = self.ask()
        self.reply(question["answer"], row)
        self.sent.clear()
        self.reply(question["answer"], row, uid=2, name="второй")
        self.assertIsNone(self.daily(2))
        self.assertEqual([], self.sent)


class DailyTest(BotTest):
    """Дневная статистика, /top и итоги дня."""

    def add_score(self, uid, name, points, correct=None):
        today = bot.ensure_day(self.conn)
        self.conn.execute(
            "INSERT INTO daily(day, user_id, name, points, correct) VALUES(?,?,?,?,?)",
            (today, uid, name, points, points if correct is None else correct),
        )
        self.conn.commit()

    def test_new_day_resets_daily(self):
        self.add_score(1, "Вася", 3)
        bot.state_set(self.conn, "day", "2000-01-01")
        bot.ensure_day(self.conn)
        self.assertEqual(0, self.conn.execute("SELECT COUNT(*) c FROM daily").fetchone()["c"])
        self.assertEqual(bot.day_key(), bot.state_get(self.conn, "day"))

    def test_top_shows_today_and_skips_zero_points(self):
        self.add_score(1, "Вася", 2)
        self.add_score(2, "Петя", 0)
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/top"))
        self.assertIn("Счёт за сегодня", self.sent[0])
        self.assertIn("Вася — 2", self.sent[0])
        self.assertNotIn("Петя", self.sent[0])

    def test_top_is_empty_after_day_change(self):
        self.add_score(1, "Вася", 2)
        bot.state_set(self.conn, "day", "2000-01-01")
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/top"))
        self.assertIn("никто не набрал", self.sent[0])

    def test_summary_sent_once(self):
        self.add_score(1, "Вася", 2)
        self.sent.clear()
        self.assertTrue(bot.send_day_summary(self.conn))
        self.assertIn("🏁 Итоги дня", self.sent[0])
        self.assertIn("Вася — 2", self.sent[0])
        self.sent.clear()
        self.assertFalse(bot.send_day_summary(self.conn))
        self.assertEqual([], self.sent)

    def test_tick_summarises_at_end_of_window(self):
        bot.can_ask = lambda now: False
        self.add_score(1, "Вася", 1)
        self.sent.clear()
        self.assertEqual("summary", bot.tick(self.conn, datetime.now(bot.TZ_UFA)))
        self.assertTrue(any("🏁 Итоги дня" in s for s in self.sent))
        self.sent.clear()
        self.assertEqual("idle", bot.tick(self.conn, datetime.now(bot.TZ_UFA)))
        self.assertEqual([], self.sent)


class AnswerOrderTest(unittest.TestCase):
    """Планировщик не вклинивается между закрытием раунда и поздравлением."""

    def setUp(self):
        self._saved = {name: getattr(bot, name) for name in
                       ("send", "api", "DB_PATH", "can_ask", "in_day", "is_chat_admin", "CHAT_ID")}
        self._tmp = tempfile.TemporaryDirectory()
        # у планировщика своё соединение, поэтому база — файл: :memory: не виден другому потоку
        bot.DB_PATH = os.path.join(self._tmp.name, "quizbot.db")
        bot.CHAT_ID = CHAT
        bot.can_ask = lambda now: True
        bot.in_day = lambda now: True
        bot.is_chat_admin = lambda msg: True
        bot._last_answer_ts.clear()
        self.sent = []
        self._ids = itertools.count(1)
        self.congrats_sending = threading.Event()
        self.release_congrats = threading.Event()
        self.threads = []
        bot.send = self._send
        self.conn = bot.db()
        self.scheduler_conn = bot.db()

    def tearDown(self):
        self.release_congrats.set()
        for thread in self.threads:
            thread.join(5)
        self.conn.close()
        self.scheduler_conn.close()
        for name, value in self._saved.items():
            setattr(bot, name, value)
        self._tmp.cleanup()

    def _send(self, text, reply_to=None, chat_id=None):
        # сообщение появляется в чате в момент возврата отправки, поэтому тест
        # придерживает поздравление и смотрит, что успеет отправить планировщик
        if text.startswith("✅"):
            self.congrats_sending.set()
            self.release_congrats.wait(5)
        self.sent.append(text)
        return {"result": {"message_id": next(self._ids)}}

    def test_congratulation_goes_before_next_question(self):
        self.assertTrue(bot.ask_question(self.conn))
        row = bot.active_round(self.conn)
        question = bot.question_base().get(row["qid"])
        self.sent.clear()

        msg = {"chat": {"id": CHAT}, "from": {"id": 1, "username": "игрок"},
               "text": question["answer"], "message_id": 101,
               "reply_to_message": {"message_id": row["message_id"]}}
        answerer = threading.Thread(target=bot.handle_message, args=(self.conn, msg))
        self.threads.append(answerer)
        answerer.start()
        self.assertTrue(self.congrats_sending.wait(5), "поздравление не отправлялось")

        errors = []

        def run_tick():
            try:
                bot.tick(self.scheduler_conn, datetime.now(bot.TZ_UFA))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        ticker = threading.Thread(target=run_tick)
        self.threads.append(ticker)
        ticker.start()
        time.sleep(0.3)                  # планировщик успевает дойти до отправки вопроса
        self.assertEqual([], [s for s in self.sent if s.startswith("❓")],
                         "вопрос ушёл раньше поздравления")

        self.release_congrats.set()
        answerer.join(5)
        ticker.join(5)
        self.assertFalse(answerer.is_alive())
        self.assertFalse(ticker.is_alive())
        self.assertEqual([], errors)
        self.assertEqual(["✅", "❓"], [s[0] for s in self.sent],
                         "порядок сообщений: сначала поздравление")
        self.assertEqual(1, len([s for s in self.sent if s.startswith("❓")]),
                         "планировщик задал второй вопрос")


class CommandsTest(BotTest):
    def test_next_requires_admin(self):
        row, _ = self.ask()
        self.conn.execute("UPDATE rounds SET started_at=? WHERE id=?",
                          (time.time() - 60, row["id"]))
        self.conn.commit()
        bot.is_chat_admin = lambda msg: False
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/next"))
        self.assertEqual([], self.sent)
        self.assertEqual(row["id"], bot.active_round(self.conn)["id"])

    def test_next_switches_question(self):
        row, _ = self.ask()
        self.conn.execute("UPDATE rounds SET started_at=? WHERE id=?",
                          (time.time() - 60, row["id"]))
        self.conn.commit()
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/next"))
        self.assertTrue(self.sent[0].startswith("Хорошо, пропустим этот вопрос. Ответ был"))
        self.assertEqual(1, len(self.questions_sent()))

    def test_help_lists_current_commands(self):
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/help"))
        self.assertIn("/next", self.sent[0])
        self.assertIn("/top", self.sent[0])
        self.assertNotIn("/skip", self.sent[0])
        self.assertNotIn("/quiz", self.sent[0])

    def test_removed_commands_do_nothing(self):
        self.ask()
        for text in ("/skip", "/answer", "/quiz"):
            with self.subTest(command=text):
                self.sent.clear()
                bot.handle_message(self.conn, self.message(text))
                self.assertEqual([], self.sent)

    def test_public_menu_has_no_admin_commands(self):
        public = {c["command"] for c in bot.PUBLIC_COMMANDS}
        admin = {c["command"] for c in bot.ADMIN_COMMANDS}
        self.assertEqual({"top", "help"}, public)
        self.assertIn("next", admin)
        self.assertNotIn("skip", admin | public)
        self.assertNotIn("quiz", admin | public)

    def test_menu_has_no_duplicate_commands(self):
        for menu in (bot.PUBLIC_COMMANDS, bot.ADMIN_COMMANDS):
            names = [c["command"] for c in menu]
            self.assertEqual(len(names), len(set(names)), f"дубль команды в меню: {names}")


class AdminRightsTest(unittest.TestCase):
    """Админ — только статус в чате; отдельного списка id нет."""

    def setUp(self):
        self._saved = (bot.api, bot.CHAT_ID)
        bot.CHAT_ID = CHAT

    def tearDown(self):
        bot.api, bot.CHAT_ID = self._saved

    def status(self, value):
        bot.api = lambda method, **kw: {"result": {"status": value}}
        return bot.is_chat_admin({"from": {"id": 7}})

    def test_chat_admins_are_admins(self):
        for status in ("creator", "administrator"):
            with self.subTest(status=status):
                self.assertTrue(self.status(status))

    def test_members_are_not_admins(self):
        for status in ("member", "restricted", "left", "kicked"):
            with self.subTest(status=status):
                self.assertFalse(self.status(status))

    def test_api_failure_is_not_admin(self):
        def boom(method, **kw):
            raise OSError("сеть")

        bot.api = boom
        self.assertFalse(bot.is_chat_admin({"from": {"id": 7}}))
        self.assertFalse(bot.is_chat_admin({}))


class RoundTest(BotTest):
    def test_second_ask_does_not_create_round(self):
        self.ask()
        self.sent.clear()
        self.assertFalse(bot.ask_question(self.conn))
        self.assertEqual([], self.questions_sent())
        self.assertEqual(1, self.conn.execute(
            "SELECT COUNT(*) c FROM rounds WHERE closed=0").fetchone()["c"])

    def test_failed_send_does_not_burn_question(self):
        def boom(*args, **kwargs):
            raise OSError("сеть")

        bot.send = boom
        with self.assertRaises(OSError):
            bot.ask_question(self.conn)
        self.assertEqual([], bot.state_get(self.conn, "used", []))
        self.assertIsNone(bot.active_round(self.conn))

    def test_close_round_is_idempotent(self):
        row, _ = self.ask()
        self.sent.clear()
        self.assertTrue(bot.close_round(self.conn, row))
        self.assertFalse(bot.close_round(self.conn, row))
        self.assertEqual(1, sum(1 for s in self.sent if s.startswith("Ответ:")))


class SignalTest(unittest.TestCase):
    """Остановка контейнера: SIGTERM должен завершать процесс сразу."""

    def test_terminate_exits(self):
        with self.assertRaises(SystemExit):
            bot.terminate(signal.SIGTERM, None)

    def test_install_signal_handlers(self):
        saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            bot.install_signal_handlers()
            self.assertIs(signal.getsignal(signal.SIGTERM), bot.terminate)
            self.assertIs(signal.getsignal(signal.SIGINT), bot.terminate)
        finally:
            for sig, handler in saved.items():
                signal.signal(sig, handler)


class SchemaTest(unittest.TestCase):
    def test_tables(self):
        saved = bot.DB_PATH
        bot.DB_PATH = ":memory:"
        try:
            conn = bot.db()
            tables = {r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            conn.close()
        finally:
            bot.DB_PATH = saved
        self.assertEqual({"rounds", "state", "daily"}, tables - {"sqlite_sequence"})


if __name__ == "__main__":
    unittest.main()