"""Розмова з ботом від початку до кінця, без мережі: справжні обробники,
а замість серверів Telegram — підробка, що записує надіслане."""
import asyncio
import json
import os
import pathlib
import tempfile
import time

os.environ["TURSO_DATABASE_URL"] = ""  # ніколи не чіпаємо справжню базу
os.environ.setdefault("SECRET_SALT", "test")

from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

import engine
import storage

storage.DB_PATH = pathlib.Path(tempfile.mkdtemp()) / "t.db"
storage.init()

import bot

A, B, STRANGER, GROUP = 11, 22, 99, -500
NAMES = {A: "Аліса", B: "Богдан <3", STRANGER: "Чужий"}
bot.ALLOWED_USERS = {A, B}
sent: list[dict] = []


class FakeTelegram(BaseRequest):
    read_timeout = 5

    async def initialize(self): ...
    async def shutdown(self): ...

    async def do_request(self, url, method, request_data=None, **_):
        name = url.rsplit("/", 1)[1]
        p = request_data.parameters if request_data else {}
        result = True
        if name == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "b", "username": "b"}
        elif name == "getWebhookInfo":
            result = {"url": "", "has_custom_certificate": False, "pending_update_count": 2,
                      "last_error_date": 1766000000, "last_error_message": "503"}
        elif name in ("sendMessage", "sendPhoto"):
            files = request_data.multipart_data if request_data.contains_files else None
            sent.append({"chat": p["chat_id"], "text": p.get("text") or p.get("caption"),
                         "keys": p.get("reply_markup"), "photo": bool(files)})
            result = {"message_id": len(sent), "date": 0,
                      "chat": {"id": p["chat_id"], "type": "private"}}
        return 200, json.dumps({"ok": True, "result": result}).encode()


n_update = 0


def who(uid, chat):
    return ({"id": uid, "is_bot": False, "first_name": NAMES[uid]},
            {"id": chat or uid, "type": "group" if chat else "private"})


async def feed(app, kind, body):
    global n_update
    n_update += 1
    start = len(sent)
    await app.process_update(Update.de_json({"update_id": n_update, kind: body}, app.bot))
    return sent[start:]


async def write(app, uid, text, chat=None):
    user, ch = who(uid, chat)
    msg = {"message_id": 1, "date": 0, "from": user, "chat": ch, "text": text}
    if text.startswith("/"):
        msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
    return await feed(app, "message", msg)


async def press(app, uid, data, chat=None):
    user, ch = who(uid, chat)
    return await feed(app, "callback_query", {
        "id": "1", "from": user, "chat_instance": "1", "data": data,
        "message": {"message_id": 1, "date": 0, "chat": ch, "text": "x"}})


def find_key(messages, label):
    """data кнопки з таким написом у надісланих повідомленнях."""
    for m in messages:
        for row in (m["keys"] or {}).get("inline_keyboard", []):
            for k in row:
                if label in k["text"]:
                    return k["callback_data"]
    raise AssertionError(f"немає кнопки «{label}»: {messages}")


def show(title, messages):
    print(f"\n--- {title}")
    for m in messages:
        keys = " | ".join(k["text"] for row in (m["keys"] or {}).get("inline_keyboard", [])
                          for k in row)
        print(f"[{m['chat']}]{' 🖼' if m['photo'] else ''} {m['text']}"
              + (f"\n   [{keys}]" if keys else ""))


async def main():
    app = bot.build_app(Application.builder().token("1:x").request(FakeTelegram())
                        .get_updates_request(FakeTelegram()))
    await app.initialize()
    await bot._post_init(app)

    # чужого не пускаємо ні словом, ні кнопкою
    assert "приватна" in (await write(app, STRANGER, "кіт"))[0]["text"]
    assert await press(app, STRANGER, "stats") == []

    show("правила", await write(app, A, "/start"))
    await write(app, B, "/start")
    assert "більше немає" in (await write(app, A, "/hint"))[0]["text"]

    # слово дня
    day, n, rnd = bot.current()
    game = await bot.get_game(day, n)
    far, near = game.word_at(3000), game.word_at(5)
    show("перша здогадка", await write(app, A, far))
    r = await write(app, A, near)
    show("друга здогадка", r)
    assert "позиція <b>5</b>" in r[0]["text"] and "найближче" in r[0]["text"]
    assert "уже було" in (await write(app, A, near))[0]["text"]
    r = await write(app, A, "<щщщ>")
    assert "&lt;щщщ&gt;" in r[0]["text"] and storage.attempts_count(A, rnd) == 2
    assert "одне слово" in (await write(app, A, "два слова"))[0]["text"]
    show("мої слова", await press(app, A, "words"))
    r = await write(app, A, game.secret)
    show("перемога", r)
    assert "вгадано" in r[0]["text"] and r[1]["photo"] and "3 спроби" in r[1]["text"]
    assert game.secret not in r[1]["text"], "підпис картки не видає слово"
    assert "вже вгадано" in (await write(app, A, "кіт"))[0]["text"]
    assert "відкриється, коли" in (await press(app, A, "new"))[0]["text"]

    # здатися можна лише після підтвердження; у групі відповідь під спойлером
    r = await write(app, B, "/giveup", GROUP)
    assert storage.get_result(B, rnd) is None
    r = await press(app, B, find_key(r, "Так"), GROUP)
    assert f"<tg-spoiler><b>{game.secret}</b></tg-spoiler>" in r[0]["text"], r
    assert storage.get_result(B, rnd)["gave_up"] == 1
    assert await press(app, B, f"giveyes:{rnd}", GROUP)  # вдруге — без збою
    r = await press(app, B, find_key(r, "Нове слово"))
    show("новий раунд", r)
    assert [m["chat"] for m in r] == [B, A] and bot.current()[1] == 1

    # дуель: у групі не можна, виклик → згода → різні результати
    assert "особистому" in (await write(app, A, "/duel", GROUP))[0]["text"]
    r = await write(app, A, "/duel")
    show("вибір слів", r)
    r = await press(app, A, find_key(r, "Новорічні"))
    show("виклик", r)
    accept = find_key([m for m in r if m["chat"] == B], "Приймаю")
    assert "Чекаємо, поки" in (await write(app, A, "/duel"))[0]["text"]
    assert "не діє" in (await press(app, A, accept))[0]["text"], "сам себе не приймеш"
    r = await press(app, B, accept)
    show("згода", r)
    duel = storage.open_duel(A)
    secret = storage.get_secret(duel.key)
    assert duel.status == "active" and secret in engine.load_festive_words()
    assert "не діє" in (await press(app, B, accept))[0]["text"]
    # Богдан у дуелі, Аліса ще грає слово дня
    assert "Дуель" in (await write(app, B, "стіл"))[0]["text"]
    await write(app, A, "стіл")
    assert storage.attempts_count(A, duel.key) == 0
    # у групі Богдан грає слово дня навіть під час дуелі
    await write(app, B, "вода", GROUP)
    assert storage.attempts_count(B, duel.key) == 1
    # перехід до слова дня й назад зберігає прогрес
    await press(app, B, "daily")
    r = await press(app, B, f"dgo:{duel.id}")
    assert "стіл" in r[0]["text"]
    r = await write(app, B, secret)
    show("Богдан вгадав у дуелі", r)
    assert not any(secret in m["text"] for m in r if m["chat"] == A), "відповідь не видаємо"
    await press(app, A, f"dgo:{duel.id}")
    r = await write(app, A, secret)
    show("підсумок дуелі", r)
    assert storage.get_duel(duel.id).winner == A
    assert {m["chat"] for m in r if m["photo"]} == {A, B}
    assert storage.get_mode(A) is None and storage.get_mode(B) is None
    show("таблиця", await write(app, A, "/stats"))
    assert storage.get_stats(A, day).wins == 1, "дуель не рахується як слово дня"

    # прострочена дуель закривається сама, перемагає той, хто встиг
    d = storage.create_duel(A, B, False, int(time.time()) + 100)
    storage.move_duel(d.id, "pending", "active")
    await press(app, B, f"dgo:{d.id}")
    await write(app, B, bot.duel_secret(d))
    storage._query("UPDATE duels SET deadline=1 WHERE id=?", (d.id,))
    r = await write(app, A, "/duel")
    show("час вийшов", r)
    assert storage.get_duel(d.id).winner == B and "Час дуелі" in r[0]["text"]

    # відмова й скасування
    for label, uid in (("Не зараз", B), ("Скасувати", A)):
        r = await press(app, A, f"dnew:{B}:0")
        r = await press(app, uid, find_key(r, label))
        assert storage.open_duel(A) is None and {m["chat"] for m in r} == {A, B}

    # здатися в дуелі: обоє здались — нічия
    d = storage.create_duel(A, B, False, int(time.time()) + 100)
    storage.move_duel(d.id, "pending", "active")
    for uid in (A, B):
        await press(app, uid, f"dgo:{d.id}")
        r = await press(app, uid, find_key(await press(app, uid, "giveup"), "Так"))
    assert "Нічия" in r[-1]["text"] and storage.get_duel(d.id).winner == 0

    # після зміни рейтингу старі позиції перераховуються
    _, _, rnd = bot.current()
    g = await bot.get_game(*bot.current()[:2])
    storage._query("UPDATE guesses SET rank=77777 WHERE day=?", (rnd,))
    await bot.refresh_ranks(rnd, g)
    assert all(r == g.guess(w).rank for w, r in storage.get_round_path(A, rnd))

    show("діагностика", await write(app, A, "/diag"))

    # збій бази: гравець отримує пояснення, а не тишу
    real, storage.current_round = storage.current_round, lambda d: 1 / 0
    r = await write(app, A, "кіт")
    storage.current_round = real
    assert "Щось пішло не так" in r[0]["text"]
    # картка не намалювалась: результат однаково приходить текстом
    real, bot.card.draw = bot.card.draw, lambda *a, **k: 1 / 0
    r = await write(app, A, g.secret)
    bot.card.draw = real
    assert len(r) == 2 and not r[1]["photo"]
    print("\n✅ Розмова пройшла повністю")


asyncio.run(main())
