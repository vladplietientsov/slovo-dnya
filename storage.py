"""Сховище стану гри: гравці, здогадки, результати, серії.

Два режими:
  * локально — файл SQLite data/game.db;
  * на хостингу — база Turso (та сама SQLite, але в хмарі), якщо в .env
    задані TURSO_DATABASE_URL і TURSO_AUTH_TOKEN. Диск безкоштовного Render
    стирається при кожному перезапуску, тож локальний файл там не вижив би.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger("slovo.storage")

DB_PATH = Path(__file__).parent / "data" / "game.db"
TURSO_URL = os.getenv("TURSO_DATABASE_URL", "").replace("libsql://", "https://")
TURSO_TOKEN = os.getenv("TURSO_AUTH_TOKEN", "")

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        name    TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS guesses (
        user_id INTEGER NOT NULL,
        day     TEXT    NOT NULL,
        word    TEXT    NOT NULL,
        lemma   TEXT    NOT NULL,
        rank    INTEGER NOT NULL,
        ts      TEXT DEFAULT (datetime('now')),
        hint    INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS results (
        user_id  INTEGER NOT NULL,
        day      TEXT    NOT NULL,
        solved   INTEGER NOT NULL DEFAULT 0,
        gave_up  INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day)
    )""",
    # номер поточного раунду дня (0 — перше слово, далі /newword)
    """CREATE TABLE IF NOT EXISTS rounds (
        day TEXT PRIMARY KEY,
        n   INTEGER NOT NULL
    )""",
    # загадане слово кожного раунду: щоб не повторювати вже зіграні
    """CREATE TABLE IF NOT EXISTS secrets (
        day  TEXT PRIMARY KEY,
        word TEXT NOT NULL,
        ts   TEXT DEFAULT (datetime('now'))
    )""",
    # дуель: двоє гравців, окреме слово; здогадки лежать у guesses/results
    # під ключем "duel:<id>". deadline — unix-час, winner 0 — нічия
    """CREATE TABLE IF NOT EXISTS duels (
        id       INTEGER PRIMARY KEY,
        a        INTEGER NOT NULL,
        b        INTEGER NOT NULL,
        festive  INTEGER NOT NULL DEFAULT 0,
        status   TEXT    NOT NULL DEFAULT 'pending',
        deadline INTEGER NOT NULL,
        winner   INTEGER
    )""",
    # хто зараз грає дуель, а не слово дня
    """CREATE TABLE IF NOT EXISTS modes (
        user_id INTEGER PRIMARY KEY,
        duel    INTEGER NOT NULL
    )""",
]


@dataclass
class Stats:
    name: str
    wins: int
    played: int
    streak: int
    best_attempts: int | None
    best_streak: int = 0
    week: str = ""       # останні 7 днів, сьогодні — останній квадратик
    duels_won: int = 0
    duels_lost: int = 0


# ---------------------------------------------------------------- доступ до БД

def _sqlite_query(sql: str, params: tuple) -> list[dict]:
    DB_PATH.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


_turso_client: httpx.Client | None = None


def _turso_arg(v) -> dict:
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        v = int(v)
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}  # Turso хоче цілі як рядок
    if isinstance(v, float):
        return {"type": "float", "value": v}
    return {"type": "text", "value": str(v)}


def _turso_value(v: dict):
    if v["type"] == "integer":
        return int(v["value"])
    if v["type"] == "null":
        return None
    return v["value"]


# паузи між спробами достукатися до Turso, секунди
RETRY_DELAYS = (0.3, 1.0, 2.5)


def _turso_post(body: dict, read_only: bool) -> httpx.Response:
    """POST із повторами: коротка заминка мережі не має з'їдати здогадку.

    Запис повторюємо, лише коли запит точно не дійшов до бази, інакше
    здогадка могла б записатися двічі.
    """
    not_sent = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
    for delay in (*RETRY_DELAYS, None):
        try:
            resp = _turso_client.post("/v2/pipeline", json=body)
        except httpx.TransportError as e:
            if delay is None or not (read_only or isinstance(e, not_sent)):
                raise
            problem = repr(e)
        else:
            if delay is None or not read_only or resp.status_code < 500:
                resp.raise_for_status()
                return resp
            problem = f"HTTP {resp.status_code}"
        log.warning("Turso не відповіла (%s), повторюю через %s с", problem, delay)
        time.sleep(delay)
    raise AssertionError("недосяжно")


def _turso_query(sql: str, params: tuple) -> list[dict]:
    """Запит до Turso через HTTP API (https://docs.turso.tech/sdk/http)."""
    global _turso_client
    if _turso_client is None:
        _turso_client = httpx.Client(
            base_url=TURSO_URL,
            headers={"Authorization": f"Bearer {TURSO_TOKEN}"},
            timeout=15,
        )
    body = {"requests": [
        {"type": "execute",
         "stmt": {"sql": sql, "args": [_turso_arg(p) for p in params]}},
        {"type": "close"},
    ]}
    resp = _turso_post(body, read_only=sql.lstrip()[:6].upper() == "SELECT")
    first = resp.json()["results"][0]
    if first["type"] != "ok":
        raise RuntimeError(f"Turso: {first.get('error')}")
    result = first["response"]["result"]
    cols = [c["name"] for c in result["cols"]]
    return [
        {c: _turso_value(v) for c, v in zip(cols, row)}
        for row in result["rows"]
    ]


def _query(sql: str, params: tuple = ()) -> list[dict]:
    if TURSO_URL:
        return _turso_query(sql, params)
    return _sqlite_query(sql, params)


def _one(sql: str, params: tuple = ()) -> dict | None:
    rows = _query(sql, params)
    return rows[0] if rows else None


# ---------------------------------------------------------------- операції
#
# Стан гравця рахується за раундом. Ключ раунду (колонка day) — дата
# для першого слова дня і "дата#n" для наступних: старі записи лишаються чинними.

def init() -> None:
    for stmt in SCHEMA:
        _query(stmt)
    # бази, створені до появи підказок-здогадок, не мають колонки hint
    try:
        _query("SELECT hint FROM guesses LIMIT 1")
    except Exception:
        _query("ALTER TABLE guesses ADD COLUMN hint INTEGER NOT NULL DEFAULT 0")


def round_key(day: date, n: int) -> str:
    return day.isoformat() if n == 0 else f"{day.isoformat()}#{n}"


def current_round(day: date) -> int:
    row = _one("SELECT n FROM rounds WHERE day=?", (day.isoformat(),))
    return row["n"] if row else 0


def set_round(day: date, n: int) -> None:
    _query(
        "INSERT INTO rounds(day, n) VALUES(?, ?) "
        "ON CONFLICT(day) DO UPDATE SET n=excluded.n",
        (day.isoformat(), n),
    )


def get_secret(rnd: str) -> str | None:
    row = _one("SELECT word FROM secrets WHERE day=?", (rnd,))
    return row["word"] if row else None


def save_secret(rnd: str, word: str) -> str:
    """Записує слово раунду, якщо його ще немає; повертає збережене."""
    _query(
        "INSERT INTO secrets(day, word) VALUES(?, ?) ON CONFLICT(day) DO NOTHING",
        (rnd, word),
    )
    return get_secret(rnd)


def secret_history() -> list[str]:
    """Загадані слова від найдавнішого до найновішого."""
    rows = _query("SELECT word FROM secrets ORDER BY ts, rowid")
    return [r["word"] for r in rows]


def played_rounds() -> list[str]:
    """Ключі раундів, у які вже грали, але без запису в secrets."""
    keys = {r["day"] for r in _query(
        "SELECT day FROM guesses UNION SELECT day FROM results"
    ) if not r["day"].startswith("duel:")}
    for r in _query("SELECT day, n FROM rounds"):
        d = date.fromisoformat(r["day"])
        keys.update(round_key(d, k) for k in range(r["n"] + 1))
    known = {r["day"] for r in _query("SELECT day FROM secrets")}
    return sorted(keys - known, key=lambda k: (k[:10], int(k[11:] or 0)))


def finished_count(rnd: str) -> int:
    """Скільки гравців завершили раунд: вгадали або здалися."""
    row = _one(
        "SELECT COUNT(*) n FROM results WHERE day=? AND (solved=1 OR gave_up=1)",
        (rnd,),
    )
    return row["n"]


def remember_user(user_id: int, name: str) -> None:
    _query(
        "INSERT INTO users(user_id, name) VALUES(?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name",
        (user_id, name),
    )


def user_name(user_id: int) -> str:
    row = _one("SELECT name FROM users WHERE user_id=?", (user_id,))
    return row["name"] if row and row["name"] else "Гравець"


# Колонка guesses.hint лишилася від підказок, яких у грі більше немає:
# старі записи з hint=1 — не слова гравця, тож їх ніде не показуємо.

def record_guess(user_id: int, rnd: str, word: str, lemma: str, rank: int) -> None:
    _query(
        "INSERT INTO guesses(user_id, day, word, lemma, rank) VALUES(?, ?, ?, ?, ?)",
        (user_id, rnd, word, lemma, rank),
    )


def last_rank(user_id: int, rnd: str) -> int | None:
    """Позиція попередньої власної здогадки гравця — для "тепліше/холодніше"."""
    row = _one(
        "SELECT rank FROM guesses WHERE user_id=? AND day=? AND hint=0 "
        "ORDER BY rowid DESC LIMIT 1",
        (user_id, rnd),
    )
    return row["rank"] if row else None


def get_round_guesses(user_id: int, rnd: str) -> list[tuple[str, int]]:
    """(лема, позиція) — від найближчого слова."""
    return sorted(get_round_path(user_id, rnd), key=lambda x: x[1])


def get_round_path(user_id: int, rnd: str) -> list[tuple[str, int]]:
    """(лема, позиція) у тому порядку, в якому гравець називав слова."""
    rows = _query(
        "SELECT lemma, rank FROM guesses WHERE user_id=? AND day=? AND hint=0 "
        "ORDER BY rowid",
        (user_id, rnd),
    )
    return [(r["lemma"], r["rank"]) for r in rows]


def round_lemmas(rnd: str) -> list[str]:
    rows = _query("SELECT DISTINCT lemma FROM guesses WHERE day=?", (rnd,))
    return [r["lemma"] for r in rows]


def set_rank(rnd: str, lemma: str, rank: int) -> None:
    """Нова позиція слова після зміни рейтингу посеред раунду."""
    _query("UPDATE guesses SET rank=? WHERE day=? AND lemma=? AND rank<>?",
           (rank, rnd, lemma, rank))


def already_guessed_lemma(user_id: int, rnd: str, lemma: str) -> int | None:
    """Позиція, якщо гравець уже пробував цю лему в раунді, інакше None."""
    row = _one(
        "SELECT rank FROM guesses WHERE user_id=? AND day=? AND lemma=? AND hint=0 "
        "LIMIT 1",
        (user_id, rnd, lemma),
    )
    return row["rank"] if row else None


def attempts_count(user_id: int, rnd: str) -> int:
    row = _one(
        "SELECT COUNT(*) n FROM guesses WHERE user_id=? AND day=? AND hint=0",
        (user_id, rnd),
    )
    return row["n"]


def get_result(user_id: int, rnd: str) -> dict | None:
    return _one(
        "SELECT * FROM results WHERE user_id=? AND day=?",
        (user_id, rnd),
    )


def set_result(user_id: int, rnd: str, *, solved: bool, gave_up: bool,
               attempts: int) -> None:
    _query(
        "INSERT INTO results(user_id, day, solved, gave_up, attempts) "
        "VALUES(?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id, day) DO UPDATE SET "
        "solved=excluded.solved, gave_up=excluded.gave_up, attempts=excluded.attempts",
        (user_id, rnd, int(solved), int(gave_up), attempts),
    )


def _streak(solved_days: set[str], today: date) -> int:
    """Кількість днів поспіль із розгадкою, рахуючи від сьогодні чи вчора."""
    streak = 0
    cur = today
    if today.isoformat() not in solved_days:
        cur = today - timedelta(days=1)  # серія ще жива, якщо сьогодні не грали
    while cur.isoformat() in solved_days:
        streak += 1
        cur -= timedelta(days=1)
    return streak


def _best_streak(solved_days: set[str]) -> int:
    """Найдовша серія днів поспіль за весь час."""
    best = run = 0
    prev = None
    for d in sorted(map(date.fromisoformat, solved_days)):
        run = run + 1 if prev and d - prev == timedelta(days=1) else 1
        best = max(best, run)
        prev = d
    return best


def _week(solved_days: set[str], played_days: set[str], today: date) -> str:
    """🟩 вгадав, 🟥 здався, ⬜ не завершив — сім днів, сьогодні останній."""
    out = ""
    for back in range(6, -1, -1):
        d = (today - timedelta(days=back)).isoformat()
        out += "🟩" if d in solved_days else "🟥" if d in played_days else "⬜"
    return out


def get_stats(user_id: int, today: date) -> Stats:
    rows = _query(
        "SELECT day, solved, attempts FROM results "
        "WHERE user_id=? AND day NOT LIKE 'duel:%'",
        (user_id,),
    )
    solved = [r for r in rows if r["solved"]]
    # серія — за днями, тож відрізаємо номер раунду ("2026-10-18#2" -> дата)
    solved_days = {r["day"][:10] for r in solved}
    duels = _one(
        "SELECT COALESCE(SUM(winner=?), 0) won, "
        "COALESCE(SUM(winner<>? AND winner<>0), 0) lost "
        "FROM duels WHERE status='done' AND (a=? OR b=?)",
        (user_id,) * 4,
    )
    return Stats(
        name=user_name(user_id),
        wins=len(solved),
        played=len(rows),
        streak=_streak(solved_days, today),
        best_attempts=min((r["attempts"] for r in solved), default=None),
        best_streak=_best_streak(solved_days),
        week=_week(solved_days, {r["day"][:10] for r in rows}, today),
        duels_won=duels["won"],
        duels_lost=duels["lost"],
    )


def solved_on(user_id: int, day: date) -> int:
    """Скільки слів дня гравець розгадав за цей день (у всіх раундах)."""
    row = _one(
        "SELECT COUNT(*) n FROM results WHERE user_id=? AND solved=1 AND day LIKE ?",
        (user_id, day.isoformat() + "%"),
    )
    return row["n"]


def all_player_ids() -> list[int]:
    return [r["user_id"] for r in _query("SELECT user_id FROM users")]


def scoreboard(today: date) -> list[Stats]:
    return sorted(
        (get_stats(uid, today) for uid in all_player_ids()),
        key=lambda s: (s.wins, s.streak),
        reverse=True,
    )


# ---------------------------------------------------------------- дуелі

@dataclass
class Duel:
    id: int
    a: int              # хто викликав
    b: int              # кого викликали
    festive: bool
    status: str         # pending, active, done, cancelled
    deadline: int       # unix-час
    winner: int | None  # ID переможця, 0 — нічия

    @property
    def key(self) -> str:
        """Ключ раунду для таблиць guesses, results і secrets."""
        return f"duel:{self.id}"

    def rival(self, user_id: int) -> int:
        return self.b if user_id == self.a else self.a


def _duel(row: dict | None) -> Duel | None:
    return Duel(**{**row, "festive": bool(row["festive"])}) if row else None


def create_duel(a: int, b: int, festive: bool, deadline: int) -> Duel:
    return _duel(_one(
        "INSERT INTO duels(a, b, festive, deadline) VALUES(?, ?, ?, ?) RETURNING *",
        (a, b, int(festive), deadline),
    ))


def get_duel(duel_id: int) -> Duel | None:
    return _duel(_one("SELECT * FROM duels WHERE id=?", (duel_id,)))


def open_duel(user_id: int) -> Duel | None:
    """Незавершена дуель гравця (виклик або гра): вона завжди одна."""
    return _duel(_one(
        "SELECT * FROM duels WHERE (a=? OR b=?) AND status IN ('pending', 'active') "
        "ORDER BY id DESC LIMIT 1",
        (user_id, user_id),
    ))


def move_duel(duel_id: int, old: str, new: str, *, deadline: int | None = None,
              winner: int | None = None) -> bool:
    """Переводить дуель у новий стан. False — це вже зроблено раніше
    (наприклад, кнопку натиснули двічі)."""
    return bool(_query(
        "UPDATE duels SET status=?, deadline=COALESCE(?, deadline), winner=? "
        "WHERE id=? AND status=? RETURNING id",
        (new, deadline, winner, duel_id, old),
    ))


def set_mode(user_id: int, duel_id: int | None) -> None:
    """duel_id=None — гравець повертається до слова дня."""
    if duel_id is None:
        _query("DELETE FROM modes WHERE user_id=?", (user_id,))
    else:
        _query(
            "INSERT INTO modes(user_id, duel) VALUES(?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET duel=excluded.duel",
            (user_id, duel_id),
        )


def get_mode(user_id: int) -> Duel | None:
    """Дуель, яку гравець зараз грає, або None — слово дня."""
    return _duel(_one(
        "SELECT d.* FROM modes m JOIN duels d ON d.id=m.duel WHERE m.user_id=?",
        (user_id,),
    ))
