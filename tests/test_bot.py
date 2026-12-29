"""Тесты quizbot: python3 -m unittest discover -s tests -v

Сеть не используется: транспорт (send/api) подменяется, база — SQLite в памяти.
"""
import itertools
import json
import os
import signal
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402
import packs  # noqa: E402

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

    def test_ignores_stress_marks(self):
        stressed = {"id": "t5", "question": "?", "answer": "Терме́н", "aliases": []}
        for text in ["Термен", "термен", "Терме́н"]:
            with self.subTest(text=text):
                self.assertTrue(bot.is_correct(text, stressed))

    def test_accepts_answer_without_leading_preposition(self):
        place = {"id": "t6", "question": "?", "answer": "в Брюсселе", "aliases": []}
        for text in ["Брюссель", "брюсселе", "в Брюсселе"]:
            with self.subTest(text=text):
                self.assertTrue(bot.is_correct(text, place))
        self.assertFalse(bot.is_correct("Антверпен", place))

    def test_forgives_ending_in_short_word(self):
        """«пуль/пуля»: у четырёхбуквенного ответа основа в три буквы, порог не пробить."""
        currency = {"id": "t7", "question": "?", "answer": "Пуль", "aliases": []}
        for text in ["Пуль", "пуль", "Пуля", "пуля", "Пули", "пулю"]:
            with self.subTest(text=text):
                self.assertTrue(bot.is_correct(text, currency))
        for text in ["сум", "афгани", "крона"]:
            with self.subTest(text=text):
                self.assertFalse(bot.is_correct(text, currency))

    def test_does_not_forgive_consonant_typo_in_short_word(self):
        """Согласная на конце — не окончание: «стоп» не должен стать «столом»."""
        table = {"id": "t8", "question": "?", "answer": "Стол", "aliases": []}
        for text in ["стол", "Стол", "стола", "столе"]:
            with self.subTest(text=text):
                self.assertTrue(bot.is_correct(text, table))
        for text in ["стоп", "стог", "стал"]:
            with self.subTest(text=text):
                self.assertFalse(bot.is_correct(text, table))


class QuestionBaseTest(unittest.TestCase):
    """Инварианты базы вопросов."""

    def test_base_is_consistent(self):
        questions = bot.pack_base(0).questions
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
        self.threads = []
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

    def _fake_send(self, text, reply_to=None, thread=None, chat_id=None):
        self.sent.append(text)
        self.threads.append(thread)
        return {"result": {"message_id": len(self.sent)}}

    # ---- вспомогательное ---------------------------------------------------

    def ask(self):
        """Задать вопрос и вернуть (открытый раунд, вопрос из базы)."""
        self.assertTrue(bot.ask_question(self.conn))
        row = bot.active_round(self.conn)
        question = bot.pack_base(0).get(row["qid"])
        return row, question

    def message(self, text, reply_to=None, uid=1, name="игрок", thread=None):
        msg = {"chat": {"id": CHAT}, "from": {"id": uid, "username": name},
               "text": text, "message_id": 100 + uid}
        if reply_to is not None:
            msg["reply_to_message"] = {"message_id": reply_to}
        if thread is not None:
            msg["message_thread_id"] = thread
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


class ScoreLineTest(BotTest):
    """После «Верно» бот называет счёт игрока и отставание от первого места."""

    def give_points(self, uid, name, points):
        today = bot.ensure_day(self.conn)
        self.conn.execute(
            "INSERT INTO daily(day, user_id, name, points, correct) VALUES(?,?,?,?,?) "
            "ON CONFLICT(day, user_id) DO UPDATE SET points=excluded.points, name=excluded.name",
            (today, uid, name, points, points),
        )
        self.conn.commit()

    def verdict(self, uid=1, name="игрок"):
        row, question = self.ask()
        self.sent.clear()
        self.reply(question["answer"], row, uid=uid, name=name)
        return self.sent[0]

    def test_shows_gap_to_the_leader(self):
        self.give_points(2, "лидер", 3)
        self.assertIn("У вас 1 очко, до первого места 2 очка.", self.verdict())

    def test_first_place_when_nobody_is_ahead(self):
        self.assertIn("У вас 1 очко, вы на первом месте.", self.verdict())

    def test_shared_first_place_counts_as_first(self):
        self.give_points(2, "лидер", 1)
        self.assertIn("вы на первом месте", self.verdict())

    def test_points_reset_with_new_day(self):
        self.give_points(2, "лидер", 5)
        bot.state_set(self.conn, "day", "2000-01-01")
        self.assertIn("вы на первом месте", self.verdict())

    def test_plural_forms(self):
        cases = {1: "1 очко", 2: "2 очка", 4: "4 очка", 5: "5 очков", 11: "11 очков",
                 21: "21 очко", 22: "22 очка", 111: "111 очков", 112: "112 очков"}
        for n, text in cases.items():
            with self.subTest(n=n):
                self.assertEqual(text, bot.plural_points(n))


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
        self.hold_prefix = "✅"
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

    def _send(self, text, reply_to=None, thread=None, chat_id=None):
        # сообщение появляется в чате в момент возврата отправки, поэтому тест
        # придерживает поздравление и смотрит, что успеет отправить планировщик
        if text.startswith(self.hold_prefix):
            self.congrats_sending.set()
            self.release_congrats.wait(5)
        self.sent.append(text)
        return {"result": {"message_id": next(self._ids)}}

    def test_congratulation_goes_before_next_question(self):
        self.assertTrue(bot.ask_question(self.conn))
        row = bot.active_round(self.conn)
        question = bot.pack_base(0).get(row["qid"])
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

    def test_skip_reveal_goes_before_next_question(self):
        """«/next»: ответ на пропущенный вопрос уходит раньше нового вопроса."""
        self.assertTrue(bot.ask_question(self.conn))
        row = bot.active_round(self.conn)
        self.conn.execute("UPDATE rounds SET started_at=? WHERE id=?",
                          (time.time() - 60, row["id"]))
        self.conn.commit()
        self.sent.clear()
        self.hold_prefix = "Хорошо, пропустим"

        msg = {"chat": {"id": CHAT}, "from": {"id": 1, "username": "админ"},
               "text": "/next", "message_id": 102}
        skipper = threading.Thread(target=bot.handle_message, args=(self.conn, msg))
        self.threads.append(skipper)
        skipper.start()
        self.assertTrue(self.congrats_sending.wait(5), "ответ на пропуск не отправлялся")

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
                         "новый вопрос ушёл раньше ответа на пропущенный")

        self.release_congrats.set()
        skipper.join(5)
        ticker.join(5)
        self.assertEqual([], errors)
        self.assertTrue(self.sent[0].startswith("Хорошо, пропустим этот вопрос"),
                        "первым должен идти ответ на пропущенный вопрос")
        self.assertTrue(self.sent[1].startswith("❓"))
        self.assertEqual(1, len([s for s in self.sent if s.startswith("❓")]))


class CommandsTest(BotTest):
    def ask_old(self):
        """Вопрос, который висит дольше 10 секунд — его можно менять."""
        row, question = self.ask()
        self.conn.execute("UPDATE rounds SET started_at=? WHERE id=?",
                          (time.time() - 60, row["id"]))
        self.conn.commit()
        return row, question

    def test_one_player_does_not_switch_question(self):
        row, _ = self.ask_old()
        bot.is_chat_admin = lambda msg: False
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/next", uid=11, name="один"))
        self.assertIn("1 из 3", self.sent[0])
        self.assertEqual([], self.questions_sent())
        self.assertEqual(row["id"], bot.active_round(self.conn)["id"])

    def test_three_players_switch_question(self):
        row, _ = self.ask_old()
        bot.is_chat_admin = lambda msg: False
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/next", uid=11, name="один"))
        bot.handle_message(self.conn, self.message("/next", uid=12, name="два"))
        self.assertIn("2 из 3", self.sent[-1])
        self.assertEqual(row["id"], bot.active_round(self.conn)["id"])
        bot.handle_message(self.conn, self.message("/next", uid=13, name="три"))
        self.assertTrue(any(s.startswith("Хорошо, пропустим этот вопрос. Ответ был")
                            for s in self.sent))
        self.assertEqual(1, len(self.questions_sent()))
        self.assertNotEqual(row["id"], bot.active_round(self.conn)["id"])

    def test_repeated_vote_counts_once(self):
        row, _ = self.ask_old()
        bot.is_chat_admin = lambda msg: False
        self.sent.clear()
        for _ in range(3):
            bot.handle_message(self.conn, self.message("/next", uid=11, name="один"))
        self.assertEqual(row["id"], bot.active_round(self.conn)["id"])
        self.assertEqual(1, len(self.sent), "на повторные голоса бот не отвечает")

    def test_votes_start_over_on_new_question(self):
        self.ask_old()
        bot.is_chat_admin = lambda msg: False
        for uid in (11, 12, 13):
            bot.handle_message(self.conn, self.message("/next", uid=uid, name=f"игрок{uid}"))
        new_row = bot.active_round(self.conn)
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/next", uid=14, name="новый"))
        self.assertIn("1 из 3", self.sent[-1])
        self.assertEqual(new_row["id"], bot.active_round(self.conn)["id"])

    def test_next_switches_question(self):
        self.ask_old()
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/next"))
        self.assertTrue(self.sent[0].startswith("Хорошо, пропустим этот вопрос. Ответ был"))
        self.assertEqual(1, len(self.questions_sent()))

    def test_skip_reveals_explanation(self):
        """При пропуске показываем не только ответ, но и комментарий, если он есть."""
        _, question = self.ask_old()
        question["comment"] = "пояснение к пропущенному вопросу"
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/next"))
        text = self.sent[0]
        self.assertIn(question["answer"], text)
        self.assertIn("пояснение к пропущенному вопросу", text)

    def test_timeout_reveals_explanation(self):
        """Автозакрытие по таймеру тоже показывает комментарий."""
        row, question = self.ask()
        question["comment"] = "пояснение по таймеру"
        self.conn.execute("UPDATE rounds SET deadline=? WHERE id=?",
                          (time.time() - 1, row["id"]))
        self.conn.commit()
        self.sent.clear()
        bot.tick(self.conn, datetime.now(bot.TZ_UFA))
        text = next(s for s in self.sent if s.startswith("Ответ:"))
        self.assertIn(question["answer"], text)
        self.assertIn("пояснение по таймеру", text)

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

    def test_menus_list_expected_commands(self):
        public = {c["command"] for c in bot.PUBLIC_COMMANDS}
        admin = {c["command"] for c in bot.ADMIN_COMMANDS}
        self.assertEqual({"top", "help", "next", "resume"}, public)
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


class PackStoreTest(unittest.TestCase):
    """Каталог паков: список, загрузка, битые файлы, метки сложности."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = packs.PackStore(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def write_pack(self, pack_id=7):
        data = {
            "pack": {"id": pack_id, "title": "Тестовый пак", "truedl": 3.0,
                     "difficulty": "лёгкий"},
            "questions": [{"id": f"gq{pack_id}1", "question": "?", "answer": "Ответ",
                           "aliases": []}],
        }
        (Path(self.tmp.name) / f"{pack_id}.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_lists_and_loads(self):
        self.write_pack()
        items = self.store.list()
        self.assertEqual([7], [item["id"] for item in items])
        self.assertEqual(1, items[0]["count"])
        self.assertEqual("Ответ", self.store.get(7).get("gq71")["answer"])
        self.assertIsNone(self.store.get(99))

    def test_ignores_broken_files(self):
        (Path(self.tmp.name) / "8.json").write_text("{oops", encoding="utf-8")
        self.assertEqual([], self.store.list())
        self.assertIsNone(self.store.get(8))

    def test_difficulty_label(self):
        self.assertEqual("лёгкий", packs.difficulty_label(5.0))
        self.assertEqual("средний", packs.difficulty_label(5.1))
        self.assertEqual("средний", packs.difficulty_label(7.0))
        self.assertEqual("сложный", packs.difficulty_label(7.1))
        self.assertEqual("—", packs.difficulty_label(None))


class PackCommandTest(BotTest):
    """Админ выбирает пак: список, переключение, раунд помнит свой пак."""

    def setUp(self):
        super().setUp()
        self._saved_packs = (bot.PACKS_DIR, bot._pack_store)
        self.tmp = tempfile.TemporaryDirectory()
        bot.PACKS_DIR = Path(self.tmp.name)
        bot._pack_store = packs.PackStore(bot.PACKS_DIR)
        data = {
            "pack": {"id": 7, "title": "Тестовый пак", "truedl": 3.0, "difficulty": "лёгкий"},
            "questions": [{"id": "gq71", "question": "Вопрос из пака?", "answer": "Пак",
                           "aliases": [], "comment": "пояснение", "author": "Автор пака"}],
        }
        (bot.PACKS_DIR / "7.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")
        base = {
            "pack": {"id": 0, "title": "Основная база", "truedl": None, "difficulty": "—"},
            "questions": [{"id": "q0001", "question": "Вопрос из базы?", "answer": "База",
                           "aliases": []}],
        }
        (bot.PACKS_DIR / "0.json").write_text(
            json.dumps(base, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()
        bot.PACKS_DIR, bot._pack_store = self._saved_packs
        super().tearDown()

    def test_list_shows_packs(self):
        bot.handle_message(self.conn, self.message("/pack"))
        self.assertTrue(any("7 · Тестовый пак · лёгкий" in text for text in self.sent))

    def test_select_switches_and_round_remembers_pack(self):
        bot.handle_message(self.conn, self.message("/pack 7"))
        row = bot.active_round(self.conn)
        self.assertEqual(7, row["pack"])
        self.assertEqual("Вопрос из пака?", bot.question_for_round(row)["question"])
        bot.handle_message(self.conn, self.message("/pack 0"))
        self.assertEqual(0, bot.selected_pack(self.conn))
        self.assertEqual("Вопрос из пака?", bot.question_for_round(row)["question"])
        new_row = bot.active_round(self.conn)
        self.assertEqual(0, new_row["pack"])
        self.assertIsNotNone(bot.pack_base(0).get(new_row["qid"]))
        self.assertEqual("Вопрос из базы?", bot.question_for_round(new_row)["question"])

    def test_main_alias_is_gone(self):
        bot.handle_message(self.conn, self.message("/pack main"))
        self.assertEqual(0, bot.selected_pack(self.conn))
        self.assertTrue(any("Выберите пак" in text for text in self.sent))

    def test_migration_replaces_null_pack_with_zero(self):
        """Старая база: rounds.pack без NOT NULL, state pack = JSON null."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            conn = sqlite3.connect(path)
            conn.executescript(
                """
                CREATE TABLE rounds (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, qid TEXT NOT NULL,
                    chat_id INTEGER NOT NULL, message_id INTEGER,
                    started_at REAL NOT NULL, deadline REAL,
                    closed INTEGER DEFAULT 0, winner_id INTEGER, winner_name TEXT,
                    pack INTEGER, thread INTEGER);
                CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO rounds(qid, chat_id, started_at, pack) VALUES('q0001', 1, 1.0, NULL);
                INSERT INTO state(key, value) VALUES('pack', 'null');
                """
            )
            conn.commit()
            conn.close()
            saved = bot.DB_PATH
            bot.DB_PATH = str(path)
            try:
                conn = bot.db()
            finally:
                bot.DB_PATH = saved
            with conn:
                info = {r["name"]: r for r in conn.execute("PRAGMA table_info(rounds)")}
                self.assertEqual(1, info["pack"]["notnull"])
                self.assertEqual(0, conn.execute("SELECT pack FROM rounds").fetchone()["pack"])
                self.assertEqual(0, bot.selected_pack(conn))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO rounds(qid, chat_id, started_at, pack) VALUES('q3', 1, 1.0, NULL)")
            conn.close()

    def test_unknown_pack_is_reported(self):
        bot.handle_message(self.conn, self.message("/pack 999"))
        self.assertTrue(any("999" in text for text in self.sent))

    def test_non_admin_is_silent(self):
        bot.is_chat_admin = lambda msg: False
        bot.handle_message(self.conn, self.message("/pack 7"))
        self.assertEqual([], self.sent)


class PackExhaustionTest(BotTest):
    """Пак не повторяет вопросы; когда кончился — пауза и уведомление админам."""

    def setUp(self):
        super().setUp()
        self._saved_packs = (bot.PACKS_DIR, bot._pack_store)
        self.tmp = tempfile.TemporaryDirectory()
        bot.PACKS_DIR = Path(self.tmp.name)
        bot._pack_store = packs.PackStore(bot.PACKS_DIR)
        self.write_pack(7, [("gq71", "Первый?", "Раз"), ("gq72", "Второй?", "Два")])
        self.write_pack(8, [("gq81", "Третий?", "Три")])
        bot.api = lambda method, **params: {"result": [{"user": {"username": "boss"}}]}

    def tearDown(self):
        self.tmp.cleanup()
        bot.PACKS_DIR, bot._pack_store = self._saved_packs
        super().tearDown()

    def write_pack(self, pack_id, questions):
        data = {
            "pack": {"id": pack_id, "title": f"Пак {pack_id}", "truedl": 3.0,
                     "difficulty": "лёгкий"},
            "questions": [{"id": qid, "question": text, "answer": answer, "aliases": []}
                          for qid, text, answer in questions],
        }
        (bot.PACKS_DIR / f"{pack_id}.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def exhaust(self, pack_id=7):
        bot.state_set(self.conn, "pack", pack_id)
        ids = [question["id"] for question in bot._pack_store.get(pack_id).questions]
        bot.state_set(self.conn, "used", ids)
        self.sent.clear()

    def test_exhaustion_notifies_once_and_pauses(self):
        self.exhaust()
        self.assertFalse(bot.ask_question(self.conn))
        self.assertEqual(7, bot.exhausted_pack(self.conn))
        self.assertEqual(1, len(self.sent))
        self.assertIn("@boss", self.sent[0])
        self.assertIn("закончились", self.sent[0])
        self.assertFalse(bot.ask_question(self.conn))
        self.assertEqual(1, len(self.sent))
        self.assertEqual("frozen", bot.tick(self.conn, datetime.now(bot.TZ_UFA)))

    def test_pack_list_shows_remaining(self):
        bot.state_set(self.conn, "used", ["gq71", "gq72"])
        bot.handle_message(self.conn, self.message("/pack"))
        listing = next(text for text in self.sent if text.startswith("📦"))
        self.assertNotIn("7 · Пак 7", listing)          # пройденный — скрыт
        self.assertIn("8 · Пак 8", listing)
        self.assertIn("осталось 1", listing)
        self.assertIn("/pack finished", listing)

    def test_pack_finished_lists_passed_packs(self):
        bot.state_set(self.conn, "used", ["gq71", "gq72"])
        bot.handle_message(self.conn, self.message("/pack finished"))
        listing = next(text for text in self.sent if text.startswith("📦"))
        self.assertIn("Пройденные паки", listing)
        self.assertIn("7 · Пак 7", listing)
        self.assertIn("осталось 0", listing)
        self.assertNotIn("8 · Пак 8", listing)

    def test_pack_finished_empty(self):
        bot.handle_message(self.conn, self.message("/pack finished"))
        self.assertTrue(any("Пройденных паков пока нет" in t for t in self.sent))

    def test_pack_list_all_finished_message(self):
        bot.state_set(self.conn, "used", ["gq71", "gq72", "gq81"])
        bot.handle_message(self.conn, self.message("/pack"))
        self.assertTrue(any("Все паки пройдены" in t for t in self.sent))

    def test_reset_pack_restores_history_and_resumes(self):
        self.exhaust()
        self.assertFalse(bot.ask_question(self.conn))
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/reset_pack 7"))
        self.assertIsNone(bot.exhausted_pack(self.conn))
        row = bot.active_round(self.conn)
        self.assertIsNotNone(row)
        self.assertEqual(7, row["pack"])
        self.assertEqual({row["qid"]}, set(bot.state_get(self.conn, "used", [])))
        self.assertTrue(any("снова доступны" in text for text in self.sent))

    def test_reset_pack_is_admin_only(self):
        self.exhaust()
        bot.is_chat_admin = lambda msg: False
        bot.handle_message(self.conn, self.message("/reset_pack 7"))
        self.assertEqual({"gq71", "gq72"}, set(bot.state_get(self.conn, "used", [])))
        self.assertEqual([], self.sent)

    def test_reset_unknown_pack_is_reported(self):
        bot.handle_message(self.conn, self.message("/reset_pack 999"))
        self.assertTrue(any("999" in text for text in self.sent))

    def test_selecting_new_pack_lifts_exhaustion_pause(self):
        self.exhaust()
        self.assertFalse(bot.ask_question(self.conn))
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/pack 8"))
        self.assertIsNone(bot.exhausted_pack(self.conn))
        row = bot.active_round(self.conn)
        self.assertIsNotNone(row)
        self.assertEqual(8, row["pack"])

    def test_selecting_same_exhausted_pack_keeps_pause(self):
        self.exhaust()
        self.assertFalse(bot.ask_question(self.conn))
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/pack 7"))
        self.assertEqual(7, bot.exhausted_pack(self.conn))
        self.assertIsNone(bot.active_round(self.conn))
        self.assertTrue(any("/reset_pack 7" in text for text in self.sent))

    def test_main_base_is_pack_zero_and_exhausts(self):
        self.write_pack(0, [("q1", "Из базы?", "База")])
        bot.state_set(self.conn, "used", ["q1"])        # ключа pack ещё нет — это пак 0
        self.assertEqual(0, bot.selected_pack(self.conn))
        self.assertFalse(bot.ask_question(self.conn))
        self.assertEqual(0, bot.exhausted_pack(self.conn))

    def test_missing_pack_falls_back_to_base(self):
        self.write_pack(0, [("q1", "Из базы?", "База")])
        bot.state_set(self.conn, "pack", 77)
        self.assertTrue(bot.ask_question(self.conn))
        self.assertEqual(0, bot.active_round(self.conn)["pack"])


class SilentRoundsTest(BotTest):
    """Три молчаливых вопроса подряд — авто-пауза; /resume доступен всем."""

    def close_by_timeout(self, row):
        self.conn.execute("UPDATE rounds SET deadline=? WHERE id=?",
                          (time.time() - 1, row["id"]))
        self.conn.commit()
        return bot.tick(self.conn, datetime.now(bot.TZ_UFA))

    def test_three_silent_rounds_pause_the_bot(self):
        self.ask()
        for _ in range(3):
            row = bot.active_round(self.conn)
            self.assertIsNotNone(row, "вопрос должен быть задан")
            self.close_by_timeout(row)
        self.assertTrue(bot.auto_paused(self.conn))
        self.assertIsNone(bot.active_round(self.conn))
        warnings = [text for text in self.sent if "приостанавливаю" in text]
        self.assertEqual(1, len(warnings))
        self.assertIn("/resume", warnings[0])
        self.assertEqual("frozen", bot.tick(self.conn, datetime.now(bot.TZ_UFA)))

    def test_command_resets_silent_streak(self):
        bot.state_set(self.conn, "silent_rounds", 2)
        row, _ = self.ask()
        bot.handle_message(self.conn, self.message("/help", uid=5, name="игрок"))
        self.assertEqual(0, bot.state_get(self.conn, "silent_rounds", 0))
        self.close_by_timeout(row)
        self.assertFalse(bot.auto_paused(self.conn))

    def test_answer_attempt_resets_silent_streak(self):
        bot.state_set(self.conn, "silent_rounds", 2)
        row, _ = self.ask()
        self.reply("заведомо неверно", row)          # попытка ответа, пусть и мимо
        self.close_by_timeout(row)
        self.assertFalse(bot.auto_paused(self.conn))

    def test_resume_is_public_and_resumes_after_auto_pause(self):
        bot.state_set(self.conn, "auto_paused", True)
        bot.state_set(self.conn, "silent_rounds", 2)
        bot.is_chat_admin = lambda msg: False
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/resume", uid=9, name="игрок"))
        self.assertFalse(bot.auto_paused(self.conn))
        self.assertEqual(0, bot.state_get(self.conn, "silent_rounds", 0))
        self.assertTrue(any("Игра продолжается" in text for text in self.sent))
        self.assertIsNotNone(bot.active_round(self.conn))

    def test_resume_while_running_does_not_start_a_question(self):
        bot.is_chat_admin = lambda msg: False
        self.sent.clear()
        bot.handle_message(self.conn, self.message("/resume"))
        self.assertTrue(any("и так идёт" in text for text in self.sent))
        self.assertIsNone(bot.active_round(self.conn))

    def test_resume_while_stopped_points_to_start(self):
        bot.state_set(self.conn, "stopped", True)
        bot.is_chat_admin = lambda msg: False
        bot.handle_message(self.conn, self.message("/resume"))
        self.assertTrue(any("/start" in text for text in self.sent))
        self.assertIsNone(bot.active_round(self.conn))

    def test_start_clears_auto_pause(self):
        bot.state_set(self.conn, "auto_paused", True)
        bot.handle_message(self.conn, self.message("/start"))
        self.assertFalse(bot.auto_paused(self.conn))
        self.assertIsNotNone(bot.active_round(self.conn))

    def test_next_does_not_resume_auto_pause(self):
        bot.state_set(self.conn, "auto_paused", True)
        bot.handle_message(self.conn, self.message("/next"))
        self.assertTrue(any("/resume" in text for text in self.sent))
        self.assertIsNone(bot.active_round(self.conn))


class TopicTest(BotTest):
    """Форум: бот пишет в выбранную тему и игнорирует остальные."""

    def set_topic(self, thread):
        bot.handle_message(self.conn, self.message("/topic", thread=thread))
        self.sent.clear()
        self.threads.clear()

    def test_topic_is_saved_and_confirmed(self):
        bot.handle_message(self.conn, self.message("/topic", thread=42))
        self.assertEqual(42, bot.selected_topic(self.conn))
        self.assertEqual([42], self.threads)
        self.assertTrue(self.sent[0].startswith("📍"))

    def test_topic_can_be_reset_from_general(self):
        self.set_topic(42)
        bot.handle_message(self.conn, self.message("/topic"))
        self.assertIsNone(bot.selected_topic(self.conn))

    def test_questions_go_to_topic(self):
        self.set_topic(42)
        self.ask()
        self.assertEqual(42, self.threads[0])
        self.assertEqual(42, bot.active_round(self.conn)["thread"])

    def test_other_topics_are_ignored(self):
        self.set_topic(42)
        bot.handle_message(self.conn, self.message("/help", thread=7))
        bot.handle_message(self.conn, self.message("привет", thread=7))
        self.assertEqual([], self.sent)

    def test_general_chat_when_topic_unset(self):
        self.ask()
        self.assertIsNone(self.threads[0])
        self.assertIsNone(bot.active_round(self.conn)["thread"])

    def test_reveal_uses_round_topic_after_switch(self):
        self.set_topic(42)
        row, _ = self.ask()
        self.set_topic(7)               # /topic из другой темы переключает
        self.conn.execute("UPDATE rounds SET deadline=? WHERE id=?",
                          (time.time() - 1, row["id"]))
        self.conn.commit()
        bot.tick(self.conn, datetime.now(bot.TZ_UFA))
        index = next(i for i, text in enumerate(self.sent) if text.startswith("Ответ:"))
        self.assertEqual(42, self.threads[index])

    def test_non_admin_cannot_set_topic(self):
        bot.is_chat_admin = lambda msg: False
        bot.handle_message(self.conn, self.message("/topic", thread=42))
        self.assertIsNone(bot.selected_topic(self.conn))
        self.assertEqual([], self.sent)


class SchemaUpgradeTest(unittest.TestCase):
    """Старая база без колонки pack догоняется на месте."""

    def test_pack_column_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE rounds (id INTEGER PRIMARY KEY AUTOINCREMENT, qid TEXT NOT NULL, "
                "chat_id INTEGER NOT NULL, message_id INTEGER, started_at REAL NOT NULL, "
                "deadline REAL, closed INTEGER DEFAULT 0, winner_id INTEGER, winner_name TEXT)")
            conn.commit()
            conn.close()
            saved = bot.DB_PATH
            bot.DB_PATH = path
            try:
                conn = bot.db()
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(rounds)")}
                conn.close()
            finally:
                bot.DB_PATH = saved
        self.assertIn("pack", columns)


class ConverterTest(unittest.TestCase):
    """Конвертация страницы gotquestions: поля, алиасы, отбраковка, лицензии."""

    @classmethod
    def setUpClass(cls):
        tools = Path(__file__).resolve().parent.parent / "tools"
        sys.path.insert(0, str(tools))
        import gotquestions  # noqa: PLC0415
        cls.g = gotquestions
        cls.html = (Path(__file__).resolve().parent / "fixtures" / "pack_page.html").read_text(
            encoding="utf-8")

    def test_parses_header_and_questions(self):
        pack = self.g.parse_pack(self.html)
        self.assertEqual("Тестовый пак", pack["title"])
        self.assertEqual(["Александр Печеный", "Иван Тестов"], pack["editors"])
        self.assertEqual(5.5, pack["truedl"])
        self.assertEqual(3, len(pack["questions"]))

    def test_converts_and_filters(self):
        pack = self.g.parse_pack(self.html)
        licenses = {"Автор Один": "CC BY-NC-SA 4.0"}
        seen, kept, reasons = set(), [], []
        for item in pack["questions"]:
            license_name = self.g.license_of(item.get("author", ""), licenses)
            if license_name not in self.g.ALLOWED_LICENSES:
                reasons.append("лицензия")
                continue
            question, why = self.g.convert_question(item, seen, 6, license_name)
            if question:
                kept.append(question)
            else:
                reasons.append(why)
        self.assertEqual(1, len(kept))
        self.assertEqual("Ответ раз", kept[0]["answer"])
        self.assertEqual(["Ответ два", "Ответ три"], kept[0]["aliases"])
        self.assertEqual("Автор Один", kept[0]["author"])
        self.assertEqual("CC BY-NC-SA 4.0", kept[0]["license"])
        self.assertIn("раздатка", reasons)
        self.assertIn("длинный ответ", reasons)

    def test_license_rules(self):
        licenses = {"Дмитрий Жарков": "Мозговорот"}
        self.assertTrue(self.g.license_reason(["Дмитрий Жарков"], licenses))
        self.assertEqual("", self.g.license_reason(["Александр Печеный"], licenses))
        self.assertEqual("CC BY-NC-ND 4.0", self.g.license_of("Неизвестный", licenses))

    def test_expands_site_answer_markup(self):
        cases = {
            "Статуя Зевса [Олимпийского]": ("Статуя Зевса", ["Статуя Зевса Олимпийского"]),
            "[Иоганн] Штраус": ("Штраус", ["Иоганн Штраус"]),
            "[трусливый/смелый] Лев": ("трусливый Лев", ["смелый Лев"]),
            "гару́спик[ом]": ("гаруспик", ["гаруспиком"]),
            "Терме́н": ("Термен", []),
            "1. стропила": ("стропила", []),
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(expected, self.g.expand_answer(raw))

    def test_optional_part_is_dropped_from_core(self):
        core, aliases = self.g.expand_answer("С [городскими] легендами")
        self.assertEqual("С легендами", core)
        self.assertIn("С городскими легендами", aliases)

    def test_judge_instructions_are_not_aliases(self):
        for instruction in ["по смыслу", "по фамилии без уточнений",
                            "синонимичные ответы", "в любом порядке",
                            "точный ответ", "точные ответы"]:
            with self.subTest(instruction=instruction):
                self.assertEqual([], self.g.split_aliases(instruction, "Ответ"))
        self.assertEqual("снимает", self.g.split_aliases("снимает [его]", "фотографирует")[0])

    def test_review_drops_and_adds_aliases(self):
        self.assertIsNone(self.g.apply_review(
            {"id": "gq1", "answer": "Ответ", "aliases": []},
            {"gq1": {"drop": "тест"}}))
        question = self.g.apply_review(
            {"id": "gq2", "answer": "Ответ", "aliases": ["Ответ два"]},
            {"gq2": {"aliases": ["Ответ три", "Ответ два"]}})
        self.assertEqual(["Ответ два", "Ответ три"], question["aliases"])


class PackAnswerTest(unittest.TestCase):
    """Ответы паков: без разметки сайта, алиасы — не инструкции жюри."""

    @classmethod
    def setUpClass(cls):
        tools = Path(__file__).resolve().parent.parent / "tools"
        sys.path.insert(0, str(tools))
        import gotquestions  # noqa: PLC0415
        cls.g = gotquestions
        cls.questions = [question for path in sorted(bot.PACKS_DIR.glob("*.json"))
                         for question in json.loads(path.read_text(encoding="utf-8"))["questions"]]

    def test_answer_markup_is_expanded_and_typeable(self):
        if not self.questions:
            self.skipTest("паки не скачаны")
        for question in self.questions:
            with self.subTest(qid=question["id"]):
                self.assertNotRegex(question["answer"], r"[\[\]\u0301]")
                self.assertTrue(bot.is_correct(question["answer"], question))
                for alias in question.get("aliases", []):
                    self.assertFalse(self.g._JUDGE.search(alias), alias)


if __name__ == "__main__":
    unittest.main()