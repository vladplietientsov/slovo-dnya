"""Швидка перевірка логіки бота без Telegram: сховище, серії, дуелі, імпорт."""
import pathlib
import tempfile
from datetime import date, timedelta

import storage

# ізольована тимчасова БД, щоб не чіпати справжню
storage.DB_PATH = pathlib.Path(tempfile.mkdtemp()) / "t.db"
storage.init()

td_date = date.today()
td = storage.round_key(td_date, 0)
yd = storage.round_key(td_date - timedelta(days=1), 0)

# Влад: розгадав учора і сьогодні -> серія 2
storage.remember_user(1, "Влад")
storage.record_guess(1, td, "кіт", "кіт", 1)
storage.set_result(1, td, solved=True, gave_up=False, attempts=4)
storage.set_result(1, yd, solved=True, gave_up=False, attempts=7)

# Віка: розгадала тільки сьогодні -> серія 1
storage.remember_user(2, "Віка")
storage.set_result(2, td, solved=True, gave_up=False, attempts=3)

# раунди: двоє вгадали -> можна відкрити наступний
assert storage.current_round(td_date) == 0
assert storage.finished_count(td) == 2
storage.set_round(td_date, 1)
r1 = storage.round_key(td_date, 1)
assert storage.current_round(td_date) == 1 and r1 == f"{td_date.isoformat()}#1"
assert storage.finished_count(r1) == 0 and storage.get_result(1, r1) is None
# той, хто здався, теж рахується як завершив
storage.set_result(1, r1, solved=False, gave_up=True, attempts=2)
assert storage.finished_count(r1) == 1
# перемога в другому раунді додає перемогу, але не подовжує серію
storage.set_result(2, r1, solved=True, gave_up=False, attempts=9)
s2r = storage.get_stats(2, td_date)
assert s2r.wins == 2 and s2r.streak == 1, s2r
storage._query("DELETE FROM results WHERE day=?", (r1,))

# слова раундів одного дня різні, а раунд 0 — те саме слово дня, що й раніше
import engine
words = [engine.daily_secret(td_date, k) for k in range(5)]
assert len(set(words)) == 5, words
assert words[0] == engine.daily_secret(td_date)

s1 = storage.get_stats(1, td_date)
s2 = storage.get_stats(2, td_date)
print("Влад:", s1)
print("Віка:", s2)
assert s1.wins == 2 and s1.streak == 2 and s1.best_attempts == 4, s1
assert s2.wins == 1 and s2.streak == 1 and s2.best_attempts == 3, s2

board = storage.scoreboard(td_date)
print("Таблиця:", [(b.name, b.wins) for b in board])
assert board[0].name == "Влад"  # більше перемог

# дублікат-леми
assert storage.already_guessed_lemma(1, td, "кіт") == 1
assert storage.already_guessed_lemma(1, td, "пес") is None

# старі записи підказок (hint=1) гравцеві не зараховуються
storage.remember_user(3, "Тест")
storage.record_guess(3, td, "стіл", "стіл", 900)
storage.record_guess(3, td, "вухо", "вухо", 40)
storage._query("INSERT INTO guesses(user_id, day, word, lemma, rank, hint) "
               "VALUES(3, ?, 'зір', 'зір', 3, 1)", (td,))
assert storage.attempts_count(3, td) == 2 and storage.last_rank(3, td) == 40
assert storage.get_round_guesses(3, td) == [("вухо", 40), ("стіл", 900)]
assert storage.get_round_path(3, td) == [("стіл", 900), ("вухо", 40)]
assert storage.already_guessed_lemma(3, td, "зір") is None
storage._query("DELETE FROM guesses WHERE user_id=3")
storage._query("DELETE FROM users WHERE user_id=3")

# найдовша серія й тиждень
days = {"2026-12-01", "2026-12-02", "2026-12-03", "2026-12-20", "2026-12-21"}
assert storage._best_streak(days) == 3 and storage._best_streak(set()) == 0
assert storage._week(days, days | {"2026-12-22"}, date(2026, 12, 23)) == "⬜⬜⬜🟩🟩🟥⬜"

# дуель не потрапляє ні в серію, ні в перемоги, ні в список раундів
duel = storage.create_duel(1, 2, True, 10)
assert storage.open_duel(2).id == duel.id and duel.key == f"duel:{duel.id}"
storage.record_guess(1, duel.key, "сніг", "сніг", 5)
storage.set_result(1, duel.key, solved=True, gave_up=False, attempts=1)
assert storage.get_stats(1, td_date).wins == s1.wins
assert not any(k.startswith("duel") for k in storage.played_rounds())
assert storage.move_duel(duel.id, "pending", "active", deadline=99)
assert not storage.move_duel(duel.id, "pending", "active", deadline=99), "двічі не можна"
storage.set_mode(1, duel.id)
assert storage.get_mode(1).deadline == 99 and storage.get_mode(2) is None
assert storage.move_duel(duel.id, "active", "done", winner=1)
assert storage.get_stats(1, td_date).duels_won == 1
assert storage.get_stats(2, td_date).duels_lost == 1
assert storage.open_duel(1) is None
storage._query("DELETE FROM guesses WHERE day LIKE 'duel:%'")
storage._query("DELETE FROM results WHERE day LIKE 'duel:%'")

# стара база без колонки hint оновлюється сама
old_db = storage.DB_PATH
storage.DB_PATH = old_db.with_name("old.db")
storage._query("CREATE TABLE guesses (user_id INTEGER, day TEXT, word TEXT, "
               "lemma TEXT, rank INTEGER, ts TEXT)")
storage._query("INSERT INTO guesses VALUES (1, 'd', 'кіт', 'кіт', 5, '')")
storage.init()
assert storage.get_round_guesses(1, "d") == [("кіт", 5)]
storage.DB_PATH = old_db

# імпорт бота не має падати без токена
import bot
print("bot.today():", bot.today())

# вигляд повідомлень
assert bot.bar(2, 12000) == "▰" * 9 + "▱" and bot.bar(12000, 12000) == "▱" * 10
assert bot.trend(40, 900) == "  ⬆️ тепліше" and bot.trend(900, 40) == "  ⬇️ холодніше"
assert bot.trend(5, None) == ""
assert [bot.attempts_word(k) for k in (1, 2, 5, 11, 21, 22)] == [
    "1 спроба", "2 спроби", "5 спроб", "11 спроб", "21 спроба", "22 спроби"]
assert bot.date_text(date(2027, 1, 9), 1) == "9 січня, раунд 2"
share = bot.share_block("Слово дня, 12 листопада", [900, 40, 5, 1], solved=True)
assert share == "Слово дня, 12 листопада — 4 спроби\n🔥1  🟢1  🟡1", share

# уже зіграні раунди зберігають своє слово, а нові його не повторюють
assert storage.played_rounds() == [yd, td, r1], storage.played_rounds()
bot.remember_played_secrets()
assert storage.played_rounds() == []
assert storage.get_secret(td) == engine.daily_secret(td_date)
assert storage.get_secret(r1) == engine.daily_secret(td_date, 1)
assert bot.secret_for(td_date, 0) == engine.daily_secret(td_date)

# цілий список слів без жодного повтору, далі — лише найдавніші
all_words = engine.load_secret_words()
start = date(2027, 1, 10)  # поза святами, бо у свята свій набір
for k in range(len(all_words) - 3):
    bot.secret_for(start + timedelta(days=k), 0)
old, new = storage.secret_history()[:3], storage.secret_history()[3:]
assert len(new) == len(set(new)) and not set(old) & set(new)
for k in range(len(all_words), len(all_words) + 20):
    w = bot.secret_for(start + timedelta(days=k), 0)
    assert w not in storage.secret_history()[-len(all_words) // 2 - 1:-1], w
print("слова не повторюються: OK")

print("\n✅ Усі перевірки пройдено")
