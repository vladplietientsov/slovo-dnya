"""Telegram-бот гри «Слово дня».

Налаштування через .env:
  TELEGRAM_BOT_TOKEN=...       # токен від @BotFather (обовʼязково)
  SECRET_SALT=...              # випадковий рядок, від нього залежить слово дня (обовʼязково)
  ALLOWED_USERS=111,222        # Telegram ID гравців через кому
  TIMEZONE=Europe/Kyiv        # часовий пояс
  WEBHOOK_URL=https://...      # адреса сервера; без неї бот сам опитує Telegram
                               # (на Render підставляється з RENDER_EXTERNAL_URL)

Запуск: python bot.py
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import html
import logging
import os
import time
from dataclasses import dataclass
from datetime import date
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

import card
import engine
import storage

logging.basicConfig(
    format="%(asctime)s %(name)s %(levelname)s %(message)s", level=logging.INFO
)
# httpx на рівні INFO пише URL запитів, а в ньому токен бота
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("slovo")

load_dotenv()
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ALLOWED_USERS = {
    int(x) for x in os.getenv("ALLOWED_USERS", "").replace(" ", "").split(",") if x
}
TZ = ZoneInfo(os.getenv("TIMEZONE", "Europe/Kyiv"))
# Render сам задає RENDER_EXTERNAL_URL і PORT
WEBHOOK_URL = os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL")
PORT = int(os.getenv("PORT", "8080"))

# скільки гравців мають завершити слово (вгадати чи здатися), щоб відкрився /newword
FINISHED_FOR_NEW_ROUND = 2

# скільки часу дуель чекає на відповідь і скільки триває після згоди
DUEL_SECONDS = 24 * 3600

# безкоштовний Render присипляє сервер після 15 хв без вхідних запитів
KEEP_AWAKE_SECONDS = 10 * 60

STARTED = time.time()

# кеш готових ігор за раундами: слово дня, попередній раунд і кілька дуелей
GAMES_KEPT = 5
_games: dict[str, engine.Game] = {}
_games_lock = asyncio.Lock()
# щоб два одночасні /newword не перескочили через раунд
_round_lock = asyncio.Lock()


def today() -> date:
    return dt.datetime.now(TZ).date()


def current() -> tuple[date, int, str]:
    """(день, номер раунду, ключ раунду) для поточного слова."""
    day = today()
    n = storage.current_round(day)
    return day, n, storage.round_key(day, n)


def secret_for(day: date, n: int) -> str:
    """Слово раунду: збережене в БД, а нове — з тих, яких ще не було."""
    key = storage.round_key(day, n)
    word = storage.get_secret(key)
    if word is None:
        word = storage.save_secret(
            key,
            engine.pick_secret(key, storage.secret_history(), engine.is_festive(day)),
        )
    return word


def duel_secret(duel: storage.Duel) -> str:
    return storage.get_secret(duel.key) or storage.save_secret(
        duel.key,
        engine.pick_secret(duel.key, storage.secret_history(), duel.festive),
    )


def remember_played_secrets() -> None:
    """Записує слова раундів, зіграних до таблиці secrets (старим способом),
    щоб нові раунди їх не повторювали, а поточний не змінився."""
    for key in storage.played_rounds():
        day, _, n = key.partition("#")
        storage.save_secret(
            key, engine.daily_secret(date.fromisoformat(day), int(n or 0))
        )


async def _game(key: str, find_secret) -> engine.Game:
    async with _games_lock:
        if key not in _games:
            secret = find_secret()
            log.info("Будую гру на %s", key)
            game = await asyncio.to_thread(engine.Game, secret)
            for old in list(_games)[:1 - GAMES_KEPT]:
                del _games[old]
            _games[key] = game
        else:
            _games[key] = _games.pop(key)  # щойно вжита гра лишається найдовше
        return _games[key]


async def get_game(day: date, n: int) -> engine.Game:
    return await _game(storage.round_key(day, n), lambda: secret_for(day, n))


@dataclass
class Play:
    """Що зараз грає гравець: слово дня або дуель."""
    rnd: str                       # ключ раунду в базі
    day: date
    n: int
    duel: storage.Duel | None = None

    async def game(self) -> engine.Game:
        if self.duel:
            return await _game(self.duel.key, lambda: duel_secret(self.duel))
        return await get_game(self.day, self.n)


def is_private(update: Update) -> bool:
    return update.effective_chat.type == "private"


async def playing(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> Play:
    """Дуелі граємо лише в приватному чаті: у групі суперник бачив би здогадки."""
    uid = update.effective_user.id
    day, n, rnd = current()
    if is_private(update):
        duel = storage.get_mode(uid)
        if duel and duel.status == "active" and time.time() > duel.deadline:
            await conclude_duel(ctx, duel)
            duel = None
        if duel and duel.status == "active":
            res = storage.get_result(uid, duel.key)
            if not res:
                return Play(duel.key, day, n, duel)
    return Play(rnd, day, n)


def player_name(update: Update) -> str:
    u = update.effective_user
    return u.full_name or u.username or "Гравець"


async def guard(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Пропускає далі лише гравців зі списку ALLOWED_USERS."""
    user = update.effective_user
    if user and user.id in ALLOWED_USERS:
        return
    if user:
        log.warning("Чужий користувач %s (%s)", user.id, user.full_name)
        if update.callback_query:
            await update.callback_query.answer("🔒 Це приватна гра.")
        elif update.message and is_private(update):
            await update.message.reply_html(
                f"🔒 Це приватна гра. Твій Telegram ID: <code>{user.id}</code>"
            )
    raise ApplicationHandlerStop


# ---------------------------------------------------------------- вигляд

BAR_LEN = 10
# скільки найкращих слів показуємо після кожної здогадки
BEST_SHOWN = 5
TOP_SHOWN = 10
WORDS_SHOWN = 40

MONTHS = ("січня лютого березня квітня травня червня липня серпня вересня "
          "жовтня листопада грудня").split()
# серія, за яку вітаємо окремо
MILESTONES = {
    3: "Три дні поспіль, гарний розгін!",
    7: "Цілий тиждень без пропусків!",
    14: "Два тижні поспіль!",
    30: "Місяць поспіль. Сильно!",
    50: "Пʼятдесят днів поспіль!",
    100: "СТО днів поспіль. Легенда!",
}


def bar(rank: int, total: int) -> str:
    """Смужка близькості: позиція 2 — майже повна, остання у словнику — порожня."""
    filled = round(engine.closeness(rank, total) * BAR_LEN)
    return "▰" * filled + "▱" * (BAR_LEN - filled)


def trend(rank: int, prev: int | None) -> str:
    """Порівняння з попередньою здогадкою гравця."""
    if prev is None or rank == prev:
        return ""
    return "  ⬆️ тепліше" if rank < prev else "  ⬇️ холодніше"


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return f"{n} {few}"
    return f"{n} {many}"


def attempts_word(n: int) -> str:
    return plural(n, "спроба", "спроби", "спроб")


def days_word(n: int) -> str:
    return plural(n, "день", "дні", "днів")


def date_text(day: date, n: int = 0) -> str:
    return f"{day.day} {MONTHS[day.month - 1]}" + (f", раунд {n + 1}" if n else "")


def best_lines(guesses: list[tuple[str, int]], total: int,
               mark: str | None = None) -> str:
    """Найкращі слова гравця стовпчиком; щойно назване — жирним."""
    lines = []
    for lem, rank in guesses[:BEST_SHOWN]:
        name = html.escape(lem)
        if lem == mark:
            name = f"<b>{name}</b>"
        lines.append(f"{engine.rank_emoji(rank)} {bar(rank, total)} {rank} · {name}")
    return "\n".join(lines)


def spoiler(update: Update, text: str) -> str:
    """У групі ховаємо відповідь під спойлер: інший гравець ще може грати."""
    return text if is_private(update) else f"<tg-spoiler>{text}</tg-spoiler>"


def top_block(game: engine.Game, guessed: set[str]) -> str:
    """Найближчі до загаданого слова; ✅ — ті, що гравець називав сам."""
    return "\n".join(
        f"{i}. {html.escape(w)}" + (" ✅" if w in guessed else "")
        for i, w in enumerate(game.top(TOP_SHOWN), start=2)
    )


def share_block(title: str, ranks: list[int], solved: bool) -> str:
    """Підсумок без спойлерів — його можна переслати."""
    tiers = [
        ("🔥", sum(1 < r <= engine.HOT for r in ranks)),
        ("🟢", sum(engine.HOT < r <= engine.GREEN for r in ranks)),
        ("🟡", sum(engine.GREEN < r <= engine.YELLOW for r in ranks)),
        ("🔴", sum(r > engine.YELLOW for r in ranks)),
    ]
    result = attempts_word(len(ranks)) if solved else "не вгадано"
    return (f"{title} — {result}\n"
            + "  ".join(f"{e}{c}" for e, c in tiers if c)).strip()


# ---------------------------------------------------------------- кнопки

def button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=data)


def play_keys(play: Play) -> InlineKeyboardMarkup:
    """Під час гри."""
    last = (button("↩️ До слова дня", "daily") if play.duel
            else button("⚔️ Дуель", "duel"))
    return InlineKeyboardMarkup([
        [button("📝 Мої слова", "words"), button("📊 Таблиця", "stats")],
        [last, button("🏳️ Здатися", "giveup")],
    ])


def done_keys(play: Play) -> InlineKeyboardMarkup:
    """Після завершення слова."""
    row = [button("📊 Таблиця", "stats"), button("⚔️ Дуель", "duel")]
    if play.duel:
        return InlineKeyboardMarkup([row, [button("↩️ До слова дня", "daily")]])
    if storage.finished_count(play.rnd) >= FINISHED_FOR_NEW_ROUND:
        return InlineKeyboardMarkup([row, [button("🆕 Нове слово", "new")]])
    return InlineKeyboardMarkup([row])


# повідомлення з кнопками, останнє для кожного чату й гравця: під старими
# кнопки прибираємо, щоб чат не заростав
_last_keys: dict[tuple[int, int], int] = {}


async def say(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str,
              keys: InlineKeyboardMarkup | None = None) -> None:
    chat = update.effective_chat.id
    sent = await ctx.bot.send_message(chat, text, parse_mode="HTML", reply_markup=keys)
    if keys is None:
        return
    who = (chat, update.effective_user.id)
    old = _last_keys.get(who)
    _last_keys[who] = sent.message_id
    if old:
        try:
            await ctx.bot.edit_message_reply_markup(chat, old, reply_markup=None)
        except Exception as e:  # повідомлення видалили або кнопок уже немає
            log.debug("Кнопки не прибрано: %s", e)


async def tell(ctx: ContextTypes.DEFAULT_TYPE, uid: int, text: str,
               keys: InlineKeyboardMarkup | None = None) -> bool:
    """Особисте повідомлення гравцеві. False — бота заблоковано."""
    try:
        await ctx.bot.send_message(uid, text, parse_mode="HTML", reply_markup=keys)
        return True
    except Exception as e:
        log.warning("Не вдалося написати %s: %s", uid, e)
        return False


async def send_card(ctx: ContextTypes.DEFAULT_TYPE, chats: list[int], caption: str,
                    title: str, when: str, lanes: list[card.Lane], total: int,
                    note: str = "", festive: bool = False) -> None:
    """Картинка — прикраса: якщо вона не вийшла, шлемо сам підпис."""
    png = None
    try:
        png = await asyncio.to_thread(
            card.draw, title, when, lanes, total,
            note=note, festive=festive, seed=sum(map(ord, when)),
        )
    except Exception:
        log.exception("Картка не намалювалась")
    for chat in chats:
        try:
            if png:
                await ctx.bot.send_photo(chat, png, caption=caption, parse_mode="HTML")
            else:
                await ctx.bot.send_message(chat, caption, parse_mode="HTML")
        except Exception as e:
            log.warning("Картку не надіслано в %s: %s", chat, e)


# ---------------------------------------------------------------- команди

COMMANDS = [
    ("words", "усі мої слова в цьому раунді"),
    ("duel", "викликати суперника на дуель"),
    ("stats", "таблиця, серії й дуелі"),
    ("top", "найближчі слова після гри"),
    ("newword", "нове слово, коли двоє завершили"),
    ("giveup", "здатися й дізнатися слово"),
    ("help", "правила"),
]


def welcome() -> str:
    text = (
        "🎯 <b>Слово дня</b>\n"
        "Вгадай загадане слово за змістом.\n\n"
        "Пиши будь-яке слово, а я скажу його позицію. <b>1</b> — це відповідь, "
        "і що менше число, то ближче.\n\n"
        "🔥 до 10   🟢 до 100   🟡 до 1000   🔴 далі\n\n"
        "⚔️ <b>Дуель</b> — окреме слово на двох: перемагає той, хто вгадав "
        "за меншу кількість спроб.\n"
        "🔥 <b>Серія</b> росте щодня, коли вгадуєш хоча б одне слово.\n\n"
        + "\n".join(f"/{c} — {t}" for c, t in COMMANDS)
    )
    if engine.is_festive(today()):
        text = "🎄 До 6 січня всі слова святкові!\n\n" + text
    return text


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    storage.remember_user(update.effective_user.id, player_name(update))
    await say(update, ctx, welcome())


async def cmd_hint(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await say(update, ctx, "Підказок більше немає: граємо чесно 😉")


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    board = storage.scoreboard(today())
    if not board:
        await say(update, ctx, "Ще ніхто не грав. Напиши слово, щоб почати!")
        return
    blocks = []
    for i, s in enumerate(board):
        medal = "🥇🥈🥉"[i] if i < 3 else "▫️"
        won = plural(s.wins, "перемога", "перемоги", "перемог")
        lines = [f"{medal} <b>{html.escape(s.name)}</b> · {won} з {s.played}",
                 f"{s.week}  серія {s.streak}🔥"]
        extra = []
        if s.best_streak > 1:
            extra.append(f"найдовша серія: {days_word(s.best_streak)}")
        if s.best_attempts:
            extra.append(f"рекорд: {attempts_word(s.best_attempts)}")
        if s.duels_won or s.duels_lost:
            extra.append(f"дуелі {s.duels_won}:{s.duels_lost}")
        if extra:
            lines.append(" · ".join(extra))
        blocks.append("\n".join(lines))
    await say(update, ctx, "📊 <b>Таблиця</b>\n\n" + "\n\n".join(blocks)
              + "\n\n<i>Квадратики — останні 7 днів, сьогодні праворуч.</i>")


async def cmd_words(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    play = await playing(update, ctx)
    guesses = storage.get_round_guesses(uid, play.rnd)
    if not guesses:
        await say(update, ctx, "У цьому раунді ще немає слів. Напиши перше!")
        return
    shown = guesses[:WORDS_SHOWN]
    lines = [f"{engine.rank_emoji(r)} {r} · {html.escape(lem)}" for lem, r in shown]
    rest = len(guesses) - len(shown)
    await say(
        update, ctx,
        f"📝 <b>Мої слова</b> ({attempts_word(len(guesses))})\n"
        + spoiler(update, "\n".join(lines)) + (f"\n…і ще {rest}" if rest else ""),
        None if storage.get_result(uid, play.rnd) else play_keys(play),
    )


async def cmd_top(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    day, n, rnd = current()
    if not storage.get_result(uid, rnd):
        await say(update, ctx,
                  "Найближчі слова відкриються, коли вгадаєш слово дня або здасися 🙂")
        return
    game = await get_game(day, n)
    guessed = {lem for lem, _ in storage.get_round_guesses(uid, rnd)}
    await say(
        update, ctx,
        "<b>Найближчі слова до «" + spoiler(update, html.escape(game.secret)) + "»</b>\n"
        + spoiler(update, top_block(game, guessed)),
    )


# ---------------------------------------------------------------- завершення

async def finish(update: Update, ctx: ContextTypes.DEFAULT_TYPE, play: Play,
                 game: engine.Game, solved: bool) -> None:
    """Записує результат слова й показує відповідь, топ-10 і картку."""
    uid = update.effective_user.id
    path = storage.get_round_path(uid, play.rnd)
    attempts = len(path)
    storage.set_result(uid, play.rnd, solved=solved, gave_up=not solved,
                       attempts=attempts)
    word = spoiler(update, f"<b>{html.escape(game.secret)}</b>")
    near = ("\n\n<b>Найближчі слова</b>\n"
            + spoiler(update, top_block(game, {lem for lem, _ in path})))

    if play.duel:
        storage.set_mode(uid, None)
        head = (f"🐞 {word} — вгадано за {attempts_word_acc(attempts)}!" if solved
                else f"🏳️ Слово було: {word}")
        await say(update, ctx, head + near, done_keys(play))
        await after_duel_move(ctx, storage.get_duel(play.duel.id), uid)
        return

    stats = storage.get_stats(uid, play.day)
    if solved:
        head = f"🐞 {word} — вгадано!\n{attempts_word(attempts)} · серія {stats.streak}🔥"
        # серія виросла саме зараз, якщо це перше розгадане слово за день
        if storage.solved_on(uid, play.day) == 1 and stats.streak in MILESTONES:
            head += f"\n🎉 {MILESTONES[stats.streak]}"
    else:
        head = f"🏳️ Слово було: {word}"
    keys = done_keys(play)
    if len(keys.inline_keyboard) > 1:
        tail = "\n\nДвоє вже завершили, можна відкрити нове слово."
    else:
        tail = "\n\nНове слово — опівночі або коли завершить ще хтось."
    await say(update, ctx, head + near + tail, keys)
    await send_card(
        ctx, [update.effective_chat.id],
        html.escape(share_block(f"Слово дня, {date_text(play.day, play.n)}",
                                [r for _, r in path], solved)),
        "Слово дня", date_text(play.day, play.n),
        [card.Lane([r for _, r in path], solved, attempts)], game.vocab_size,
        note=f"серія {days_word(stats.streak)}" if solved and stats.streak > 1 else "",
        festive=engine.is_festive(play.day),
    )


def attempts_word_acc(n: int) -> str:
    """Знахідний відмінок: "вгадано за 1 спробу"."""
    return plural(n, "спробу", "спроби", "спроб")


async def cmd_giveup(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    play = await playing(update, ctx)
    if await already_done(update, ctx, play):
        return
    what = "Дуель зарахується як поразка. " if play.duel else ""
    await say(update, ctx, f"Точно здаєшся? {what}Слово одразу відкриється.",
              InlineKeyboardMarkup([[button("🏳️ Так, здаюся", f"giveyes:{play.rnd}"),
                                     button("Граю далі", "keep")]]))


async def on_giveup_yes(update: Update, ctx: ContextTypes.DEFAULT_TYPE, rnd: str) -> None:
    play = await playing(update, ctx)
    if play.rnd != rnd:  # кнопка зі старого повідомлення
        await say(update, ctx, "Це слово вже позаду. Зараз грає інше 🙂")
        return
    if await already_done(update, ctx, play):
        return
    storage.remember_user(update.effective_user.id, player_name(update))
    await finish(update, ctx, play, await play.game(), solved=False)


async def already_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE, play: Play) -> bool:
    res = storage.get_result(update.effective_user.id, play.rnd)
    if not res:
        return False
    text = (f"Це слово вже вгадано за {attempts_word_acc(res['attempts'])} 🐞"
            if res["solved"] else "Це слово ти вже здав.")
    keys = done_keys(play)
    if len(keys.inline_keyboard) == 1:
        text += " Нове буде опівночі, а поки можна зіграти дуель."
    await say(update, ctx, text, keys)
    return True


async def cmd_newword(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    async with _round_lock:
        day, n, rnd = current()
        finished = storage.finished_count(rnd)
        if finished < FINISHED_FOR_NEW_ROUND:
            await say(
                update, ctx,
                f"Нове слово відкриється, коли поточне вгадають або здадуться "
                f"{FINISHED_FOR_NEW_ROUND} гравці (зараз: {finished}).",
            )
            return
        await ctx.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
        old = (await get_game(day, n)).secret
        await get_game(day, n + 1)  # будуємо до перемикання, щоб гравці не чекали
        storage.set_round(day, n + 1)

    text = (
        f"🆕 <b>Нове слово!</b> Раунд {n + 2} на сьогодні.\n"
        f"Попереднє було: <b>{html.escape(old)}</b>. Пиши здогадки 🎯"
    )
    await say(update, ctx, text)
    # у приватних чатах інші гравці самі не побачать — повідомляємо їх
    if is_private(update):
        who = html.escape(player_name(update))
        for uid in rivals(update.effective_user.id):
            await tell(ctx, uid, f"{who}: нове слово відкрито.\n{text}")


# ---------------------------------------------------------------- дуелі

def rivals(uid: int) -> list[int]:
    return [x for x in storage.all_player_ids() if x != uid and x in ALLOWED_USERS]


def esc_name(uid: int) -> str:
    return html.escape(storage.user_name(uid))


async def cmd_duel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    storage.remember_user(uid, player_name(update))
    if not is_private(update):
        await say(update, ctx, "Дуелі граємо в особистому чаті зі мною: "
                               "тут суперник побачив би твої слова 🙂")
        return
    duel = await live_duel(ctx, uid)
    if duel:
        await show_duel(update, ctx, duel)
        return
    others = rivals(uid)
    if not others:
        await say(update, ctx, "Поки немає з ким грати: інший гравець має "
                               "спершу написати мені /start.")
    elif len(others) == 1:
        await choose_pack(update, ctx, others[0])
    else:
        await say(update, ctx, "⚔️ <b>Дуель</b>\nКого викликаєш?", InlineKeyboardMarkup(
            [[button(storage.user_name(x), f"dopp:{x}")] for x in others]))


async def choose_pack(update: Update, ctx: ContextTypes.DEFAULT_TYPE, rival: int) -> None:
    await say(
        update, ctx,
        f"⚔️ <b>Дуель</b>, суперник: {esc_name(rival)}\n"
        "Одне слово на двох, на гру 24 години. Перемагає той, кому "
        "вистачить менше спроб.\n\nЯкі слова?",
        InlineKeyboardMarkup([[button("🎲 Звичайні", f"dnew:{rival}:0"),
                               button("🎄 Новорічні", f"dnew:{rival}:1")]]),
    )


async def live_duel(ctx: ContextTypes.DEFAULT_TYPE, uid: int) -> storage.Duel | None:
    """Відкрита дуель гравця; прострочену закриває."""
    duel = storage.open_duel(uid)
    if duel and time.time() > duel.deadline:
        if duel.status == "pending":
            storage.move_duel(duel.id, "pending", "cancelled")
        else:
            await conclude_duel(ctx, duel)
        return None
    return duel


async def show_duel(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                    duel: storage.Duel) -> None:
    uid = update.effective_user.id
    rival = esc_name(duel.rival(uid))
    if duel.status == "pending" and uid == duel.a:
        await say(update, ctx, f"⚔️ Чекаємо, поки {rival} прийме виклик.",
                  InlineKeyboardMarkup([[button("Скасувати виклик", f"dcan:{duel.id}")]]))
    elif duel.status == "pending":
        await say(update, ctx, *invite(duel))
    elif storage.get_result(uid, duel.key):
        await say(update, ctx, f"⚔️ Твоя частина зіграна. Чекаємо на суперника: {rival}.")
    else:
        hours = max(1, round((duel.deadline - time.time()) / 3600))
        await say(update, ctx,
                  f"⚔️ Дуель триває, суперник: {rival}.\n"
                  f"Лишилося приблизно {plural(hours, 'година', 'години', 'годин')}.",
                  InlineKeyboardMarkup([[button("▶️ Грати дуель", f"dgo:{duel.id}")]]))


def invite(duel: storage.Duel) -> tuple[str, InlineKeyboardMarkup]:
    pack = "🎄 новорічне слово" if duel.festive else "🎲 звичайне слово"
    return (
        f"⚔️ <b>Виклик на дуель!</b>\n{esc_name(duel.a)} кидає рукавичку.\n"
        f"{pack}, на гру 24 години. Менше спроб — перемога.",
        InlineKeyboardMarkup([[button("⚔️ Приймаю", f"dacc:{duel.id}"),
                               button("Не зараз", f"ddec:{duel.id}")]]),
    )


async def on_duel_new(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                      rival: int, festive: bool) -> None:
    uid = update.effective_user.id
    if rival not in rivals(uid):
        return
    mine = await live_duel(ctx, uid)
    if mine:
        await show_duel(update, ctx, mine)
        return
    if await live_duel(ctx, rival):
        await say(update, ctx, f"{esc_name(rival)} вже має відкриту дуель. Спробуй пізніше.")
        return
    duel = storage.create_duel(uid, rival, festive, int(time.time()) + DUEL_SECONDS)
    if await tell(ctx, rival, *invite(duel)):
        await say(update, ctx, f"⚔️ Виклик надіслано. Чекаємо на відповідь: {esc_name(rival)}.",
                  InlineKeyboardMarkup([[button("Скасувати виклик", f"dcan:{duel.id}")]]))
    else:
        storage.move_duel(duel.id, "pending", "cancelled")
        await say(update, ctx, "Не вдалося надіслати виклик: схоже, суперник "
                               "зупинив бота.")


async def on_duel_accept(update: Update, ctx: ContextTypes.DEFAULT_TYPE, duel_id: int) -> None:
    uid = update.effective_user.id
    duel = storage.get_duel(duel_id)
    if not duel or duel.b != uid or duel.status != "pending" or time.time() > duel.deadline:
        await say(update, ctx, "Цей виклик уже не діє. Кинь свій: /duel")
        return
    if not storage.move_duel(duel.id, "pending", "active",
                             deadline=int(time.time()) + DUEL_SECONDS):
        return
    duel_secret(duel)  # слово фіксуємо одразу, однакове для обох
    await enter_duel(update, ctx, storage.get_duel(duel.id))
    await tell(ctx, duel.a, f"⚔️ {esc_name(uid)} приймає виклик! Час пішов: 24 години.",
               InlineKeyboardMarkup([[button("▶️ Грати дуель", f"dgo:{duel.id}")]]))


async def on_duel_refuse(update: Update, ctx: ContextTypes.DEFAULT_TYPE, duel_id: int) -> None:
    """Відмова суперника або скасування тим, хто викликав."""
    uid = update.effective_user.id
    duel = storage.get_duel(duel_id)
    if not duel or uid not in (duel.a, duel.b):
        return
    if not storage.move_duel(duel.id, "pending", "cancelled"):
        await say(update, ctx, "Цей виклик уже не діє.")
        return
    if uid == duel.a:
        await say(update, ctx, "Виклик скасовано.")
        await tell(ctx, duel.b, f"{esc_name(uid)} скасовує виклик на дуель.")
    else:
        await say(update, ctx, "Гаразд, іншим разом.")
        await tell(ctx, duel.a, f"{esc_name(uid)} відмовляється від дуелі. Може, пізніше.")


async def enter_duel(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                     duel: storage.Duel | None) -> None:
    uid = update.effective_user.id
    if not duel or uid not in (duel.a, duel.b) or duel.status != "active":
        await say(update, ctx, "Ця дуель уже завершена. Нова: /duel")
        return
    if time.time() > duel.deadline:
        await conclude_duel(ctx, duel)
        return
    if storage.get_result(uid, duel.key):
        await show_duel(update, ctx, duel)
        return
    storage.set_mode(uid, duel.id)
    guesses = storage.get_round_guesses(uid, duel.key)
    text = (f"⚔️ <b>Дуель</b>, суперник: {esc_name(duel.rival(uid))}\n"
            "Тепер твої слова йдуть у дуель. Повернутися до слова дня можна "
            "будь-коли, прогрес збережеться.")
    play = Play(duel.key, today(), 0, duel)
    if guesses:
        text += "\n\n" + best_lines(guesses, (await play.game()).vocab_size)
    await say(update, ctx, text, play_keys(play))


async def on_daily(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    storage.set_mode(uid, None)
    play = await playing(update, ctx)
    if await already_done(update, ctx, play):
        return
    guesses = storage.get_round_guesses(uid, play.rnd)
    text = "🎯 Тепер граємо слово дня."
    if guesses:
        text += "\n\n" + best_lines(guesses, (await play.game()).vocab_size)
    await say(update, ctx, text, play_keys(play))


async def after_duel_move(ctx: ContextTypes.DEFAULT_TYPE, duel: storage.Duel, uid: int) -> None:
    """Гравець завершив дуель: підбиваємо підсумок або кличемо суперника."""
    rival = duel.rival(uid)
    if storage.get_result(rival, duel.key):
        await conclude_duel(ctx, duel)
        return
    await tell(ctx, uid, "Чекаємо на суперника. Результат надішлю обом.")
    # кількість спроб не розкриваємо: інтрига до кінця
    await tell(ctx, rival, f"⚔️ {esc_name(uid)} завершує свою частину дуелі. Твій хід!",
               InlineKeyboardMarkup([[button("▶️ Грати дуель", f"dgo:{duel.id}")]]))


def duel_winner(duel: storage.Duel, a: dict | None, b: dict | None) -> int:
    """ID переможця, 0 — нічия. Хто не вгадав, програє тому, хто вгадав."""
    score = [r["attempts"] if r and r["solved"] else float("inf") for r in (a, b)]
    if score[0] == score[1]:
        return 0
    return duel.a if score[0] < score[1] else duel.b


async def conclude_duel(ctx: ContextTypes.DEFAULT_TYPE, duel: storage.Duel) -> None:
    results = {u: storage.get_result(u, duel.key) for u in (duel.a, duel.b)}
    winner = duel_winner(duel, results[duel.a], results[duel.b])
    if not storage.move_duel(duel.id, "active", "done", winner=winner):
        return
    for u in (duel.a, duel.b):
        mode = storage.get_mode(u)
        if mode and mode.id == duel.id:
            storage.set_mode(u, None)
    game = await _game(duel.key, lambda: duel_secret(duel))
    lanes = []
    for u in (duel.a, duel.b):
        ranks = [r for _, r in storage.get_round_path(u, duel.key)]
        res = results[u]
        lanes.append(card.Lane(ranks, bool(res and res["solved"]), len(ranks),
                               storage.user_name(u), winner == u))
    head = f"🏆 <b>Перемога: {esc_name(winner)}!</b>" if winner else "🤝 <b>Нічия!</b>"
    if not all(results.values()):
        head = "⏰ Час дуелі вийшов.\n" + head
    lines = [f"{html.escape(x.name)}: "
             + (attempts_word(x.attempts) if x.solved else "не вгадано") for x in lanes]
    await send_card(
        ctx, [duel.a, duel.b],
        head + "\n" + "\n".join(lines) + f"\nСлово: <b>{html.escape(game.secret)}</b>",
        "Дуель", date_text(today()), lanes, game.vocab_size, festive=duel.festive,
    )


# ---------------------------------------------------------------- кнопки й слова

async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    try:
        await q.answer()
    except Exception as e:  # сервер спав, і натискання застаріло; дію однак виконуємо
        log.info("Відповідь на кнопку не прийнято: %s", e)
    name, _, arg = q.data.partition(":")
    simple = {"words": cmd_words, "stats": cmd_stats, "duel": cmd_duel,
              "giveup": cmd_giveup, "new": cmd_newword, "daily": on_daily}
    if name in simple:
        await simple[name](update, ctx)
        return
    # разові кнопки: щоб не натиснули вдруге
    try:
        await q.edit_message_reply_markup(None)
    except Exception as e:
        log.debug("Кнопки не прибрано: %s", e)
    if name == "keep":
        await say(update, ctx, "Оце правильно! Пиши наступне слово 💪")
    elif name == "giveyes":
        await on_giveup_yes(update, ctx, arg)
    elif name == "dopp" and int(arg) in rivals(update.effective_user.id):
        await choose_pack(update, ctx, int(arg))
    elif name == "dnew":
        rival, festive = arg.split(":")
        await on_duel_new(update, ctx, int(rival), festive == "1")
    elif name == "dacc":
        await on_duel_accept(update, ctx, int(arg))
    elif name in ("ddec", "dcan"):
        await on_duel_refuse(update, ctx, int(arg))
    elif name == "dgo":
        await enter_duel(update, ctx, storage.get_duel(int(arg)))


async def on_guess(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()
    if not text:
        return
    if len(text.split()) > 1:
        await say(update, ctx, "Введи одне слово 🙂")
        return

    uid = update.effective_user.id
    storage.remember_user(uid, player_name(update))
    play = await playing(update, ctx)
    if await already_done(update, ctx, play):
        return

    await ctx.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
    game = await play.game()
    g = game.guess(text)
    if g is None:
        await say(
            update, ctx,
            f"Не знаю слова «{html.escape(text)}» 🤔 Спробу не зараховано. "
            "Перевір написання або спробуй інше слово.",
        )
        return
    prev = storage.already_guessed_lemma(uid, play.rnd, g.lemma)
    if prev is not None and not g.is_win:
        await say(update, ctx, f"«{html.escape(g.lemma)}» уже було — позиція {prev}.")
        return

    before = storage.get_round_guesses(uid, play.rnd)
    last = storage.last_rank(uid, play.rnd)
    if prev is None:
        storage.record_guess(uid, play.rnd, text, g.lemma, g.rank)
    if g.is_win:
        await finish(update, ctx, play, game, solved=True)
        return

    title = "⚔️ Дуель" if play.duel else (
        "🎄 Новорічне слово" if engine.is_festive(play.day) else "🎯 Слово дня")
    note = f" (як «{html.escape(g.lemma)}»)" if g.lemma != text.lower() else ""
    best = "  ⭐ найближче!" if before and g.rank < before[0][1] else trend(g.rank, last)
    guesses = sorted([*before, (g.lemma, g.rank)], key=lambda x: x[1])
    await say(
        update, ctx,
        f"<i>{title} · спроба {len(guesses)}</i>\n"
        f"{g.emoji} <b>{html.escape(text)}</b>{note} · позиція <b>{g.rank}</b>{best}\n\n"
        + best_lines(guesses, game.vocab_size, mark=g.lemma),
        play_keys(play),
    )


# ---------------------------------------------------------------- діагностика

async def cmd_diag(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Чому бот мовчав: стан вебхука, бази й памʼяті."""
    t = time.perf_counter()
    storage.current_round(today())
    db_ms = (time.perf_counter() - t) * 1000
    up = int(time.time() - STARTED)
    await say(
        update, ctx,
        "🩺 <b>Діагностика</b>\n"
        f"Працює без перезапуску: {up // 3600} год {up % 3600 // 60} хв\n"
        f"База відповідає за {db_ms:.0f} мс\n"
        f"Памʼять: {memory_mb()} МБ з 512\n"
        + html.escape(await webhook_report(ctx.bot)),
    )


def memory_mb() -> int | str:
    try:
        with open("/proc/self/status") as f:
            return next(int(x.split()[1]) // 1024 for x in f if x.startswith("VmRSS"))
    except OSError:  # не Linux
        return "?"


async def webhook_report(bot) -> str:
    info = await bot.get_webhook_info()
    text = f"Черга Telegram: {info.pending_update_count}"
    if info.last_error_date:
        when = info.last_error_date.astimezone(TZ)
        text += (f"\nОстання помилка доставки: {when:%d.%m %H:%M} — "
                 f"{info.last_error_message}")
    return text


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Збій бази чи мережі: гравець має знати, що слово треба повторити."""
    log.error("Помилка обробки", exc_info=ctx.error)
    if isinstance(update, Update) and update.effective_chat:
        await tell(ctx, update.effective_chat.id,
                   "⚠️ Щось пішло не так. Спробуй ще раз за хвилину.")


async def refresh_ranks(rnd: str, game: engine.Game) -> None:
    """Після оновлення рейтингу перераховує вже названі слова поточного
    раунду, щоб старі й нові позиції можна було порівнювати."""
    for lem in storage.round_lemmas(rnd):
        g = game.guess(lem)
        if g:
            storage.set_rank(rnd, lem, g.rank)


async def keep_awake(url: str) -> None:
    """Сам себе пінгує через публічну адресу, щоб Render не приспав сервер:
    запит Telegram на вебхук сплячий сервер будить ненадійно."""
    async with httpx.AsyncClient(timeout=30) as client:
        while True:
            await asyncio.sleep(KEEP_AWAKE_SECONDS)
            try:
                # 404 — теж добре: важливо лише, що запит дійшов до сервера
                await client.get(url)
            except httpx.HTTPError as e:
                log.warning("Пінг не вдався: %r", e)


async def _post_stop(app: Application) -> None:
    task = app.bot_data.pop("keep_awake", None)
    if task:
        task.cancel()


async def _post_init(app: Application) -> None:
    if WEBHOOK_URL:
        app.bot_data["keep_awake"] = asyncio.create_task(keep_awake(WEBHOOK_URL))
    try:
        log.info("Вебхук до старту: %s", await webhook_report(app.bot))
        await app.bot.set_my_commands([BotCommand(c, t) for c, t in COMMANDS])
    except Exception as e:  # меню команд не варте того, щоб не стартувати
        log.warning("Меню команд не оновлено: %s", e)
    log.info("Прогріваю модель...")
    day, n, rnd = current()
    await refresh_ranks(rnd, await get_game(day, n))
    log.info("Готово.")


def build_app(builder=None) -> Application:
    builder = builder or Application.builder().token(TOKEN)
    app = builder.post_init(_post_init).post_stop(_post_stop).build()
    app.add_handler(TypeHandler(Update, guard), group=-1)
    for name, handler in [
        ("start", cmd_help), ("help", cmd_help), ("words", cmd_words),
        ("duel", cmd_duel), ("stats", cmd_stats), ("top", cmd_top),
        ("newword", cmd_newword), ("giveup", cmd_giveup), ("hint", cmd_hint),
        ("diag", cmd_diag),
    ]:
        app.add_handler(CommandHandler(name, handler))
    app.add_handler(CallbackQueryHandler(on_button))
    # лише нові повідомлення: виправлена здогадка не рахується вдруге
    app.add_handler(MessageHandler(
        filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, on_guess))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    if not TOKEN:
        raise SystemExit(
            "Немає TELEGRAM_BOT_TOKEN. Створи файл .env і поклади туди токен "
            "від @BotFather (див. .env.example)."
        )
    if not os.getenv("SECRET_SALT"):
        raise SystemExit(
            "Немає SECRET_SALT у .env — без неї слово дня можна вирахувати "
            "з публічного репозиторію. Згенеруй: "
            'python -c "import secrets; print(secrets.token_hex(32))"'
        )
    if not ALLOWED_USERS:
        log.warning(
            "ALLOWED_USERS порожній — бот нікого не пустить. Напиши боту "
            "/start, він покаже твій ID, і додай його в .env."
        )
    storage.init()
    remember_played_secrets()

    app = build_app()
    if WEBHOOK_URL:
        # хостинг, що засинає: Telegram сам будить сервер запитом на вебхук.
        # secret_token — щоб сторонні не могли слати боту фальшиві оновлення
        secret = hashlib.sha256(f"webhook:{TOKEN}".encode()).hexdigest()
        log.info("Бот запущений на вебхуку (%s).", TZ)
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path="telegram",
            webhook_url=f"{WEBHOOK_URL.rstrip('/')}/telegram",
            secret_token=secret,
            allowed_updates=Update.ALL_TYPES,
            bootstrap_retries=5,  # Telegram не відповів одразу — не падаємо
        )
    else:
        log.info("Бот запущений (%s).", TZ)
        app.run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=5)


if __name__ == "__main__":
    main()
