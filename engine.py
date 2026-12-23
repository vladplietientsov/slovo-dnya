"""Рушій гри «Слово дня» (тип Contexto українською).

Лематизація здогадок ("котів" -> "кіт") — pymorphy3. Раніше ще й spaCy,
але його модель займала ~250 МБ і бот падав на Render (межа 512 МБ).
Вектори — fastText cc.uk.300, лише для початкових форм (data/vectors.npy,
див. build_vectors.py). Слово без вектора гра не знає.

Рейтинг: для загаданого слова рахуємо косинусну схожість усіх слів
словника, сортуємо. Позиція здогадки = скільки слів ближчі за неї.
Загадане слово = 1, найближче інше = 2, і далі.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
from collections import Counter
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

import numpy as np
from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).parent
DATA = ROOT / "data"

# пороги для кольорів за позицією
HOT = 10
GREEN = 100
YELLOW = 1000

# Рейтинг = суміш двох схожостей (див. Game._scores):
#   W_BASE  - вектор слова проти вектора загаданого;
#   W_ASSOC - вектор слова проти асоціацій із data/associations.txt.
# Ваги підібрані вимірюванням: test_ranking.py ховає половину асоціацій і
# дивиться, як високо рейтинг ставить сховані.
W_BASE = 0.4
W_ASSOC = 0.6
# скільки найближчих асоціацій усереднюємо для одного слова
ASSOC_TOP = 4
# надбавка самим асоціаціям: перша у списку — найбільша, остання — найменша
ASSOC_BONUS = (0.40, 0.20)
# штраф слову, що лише римується із загаданим ("ковадло" / "повидло")
RHYME_PENALTY = 0.05
# штраф словам, близьким до всього підряд, і рідкісним (data/hub.npy)
W_HUB = 0.5
RARE_PENALTY = 0.1
# граф асоціацій: списки інших загаданих слів теж кажуть, що з чим пов'язане
G_REVERSE = 0.10   # загадане є у списку цього слова: "ручка: ... зошит"
G_SHARED = 0.04    # спільна асоціація: "зошит" і "книга" обидва мають "сторінка"
G_SECOND = 0.04    # асоціація асоціації
G_MAX = 4          # більше збігів уже не додають


def _norm(word: str) -> str:
    return word.strip().lower().replace("’", "'").replace("ʼ", "'")


def lemma(word: str) -> str:
    """Початкова форма слова, у нижньому регістрі."""
    return lemmas([word])[0][0]


_NAME_TAGS = {"Name", "Surn", "Patr"}


@lru_cache(maxsize=1)
def _morph():
    import pymorphy3

    return pymorphy3.MorphAnalyzer(lang="uk")


@lru_cache(maxsize=1)
def _preferred() -> frozenset[str]:
    """Слова, яким віддаємо перевагу між розборами: іменники рейтингу й загадані.

    "грошах" може бути від "гроші" і "гріш", "хвилям" — від "хвиля" і "хвилі".
    У словнику рейтингу лише основні слова, без відмінкових форм, тож він і
    вирішує. data/vocab.txt будує build_data.py; до того — лише загадані.
    """
    path = DATA / "vocab.txt"
    vocab = path.read_text(encoding="utf-8").split() if path.exists() else []
    return (frozenset(vocab) | frozenset(load_secret_words())
            | frozenset(load_festive_words()))


def lemmas(words: list[str]) -> list[tuple[str, object]]:
    """(лема, тег pymorphy3 або None) для кожного слова — пакетом, для словника.

    Та сама логіка, що й у lemma(), тож лема здогадки й лема у словнику
    завжди збігаються.

    Коли розборів кілька ("котів" — "кіт" чи "коти"), обираємо слово зі
    словника рейтингу, а серед рівних — частіше (data/words.txt іде
    в частотному порядку).
    """
    morph = _morph()
    freq = _vectors()[0]
    preferred = _preferred()
    out = []
    for w in (_norm(x) for x in words):
        parses = [p for p in morph.parse(w) if morph.word_is_known(p.normal_form)]
        if not parses:
            out.append((w, None))
            continue
        # імена й прізвища pymorphy3 часто ставить першими ("кіт", "король",
        # "люди" -> "Люда"); звичайне слово важливіше
        common = [p for p in parses if not _NAME_TAGS & p.tag.grammemes]
        parses = common or parses
        by_form = {p.normal_form: p for p in reversed(parses)}
        order = list(by_form)
        if w in by_form and w in freq and "Pltm" not in by_form[w].tag:
            guess = w                # слово вже в початковій формі
        else:
            guess = min(order, key=lambda f: (
                f not in preferred, f not in freq, freq.get(f, 0), order.index(f)))
        own = by_form.get(w)
        alt = by_form.get(guess) if guess != w else None
        if own is not None and "Pltm" in own.tag and not (alt and "anim" in alt.tag):
            # лише множина: "сани", а не "сан"; але множина істот —
            # звичайна: "коти" -> "кіт", а не рідкісне взуття "коти"
            p = own
        else:
            p = by_form[guess]
        out.append((p.normal_form, p.tag))
    return out


@lru_cache(maxsize=1)
def _vectors() -> tuple[dict[str, int], np.ndarray]:
    """{слово: рядок} і матриця одиничних векторів (float16)."""
    words = (DATA / "words.txt").read_text(encoding="utf-8").splitlines()
    matrix = np.load(DATA / "vectors.npy")
    return {w: i for i, w in enumerate(words)}, matrix


@lru_cache(maxsize=1)
def _aliases() -> dict[str, str]:
    """{похідне: основне} із data/aliases.txt: "чемоданчик" -> "чемодан"."""
    pairs = {}
    for line in (DATA / "aliases.txt").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            a, b = line.split()
            pairs[a] = b
    # "пиріжки" -> "пиріжок" -> "пиріг"
    for a, b in pairs.items():
        while b in pairs:
            b = pairs[b]
        pairs[a] = b
    return pairs


def base_word(word: str) -> str:
    """Основне слово для зменшувальної чи хибної форми, інакше саме слово."""
    return _aliases().get(word, word)


def is_known(word: str) -> bool:
    return word in _vectors()[0]


def _vector(word: str) -> np.ndarray:
    index, matrix = _vectors()
    return matrix[index[word]].astype(np.float32)


def _g_variants(word: str) -> list[str]:
    """"гудзик" -> ["ґудзик"]: гравці часто пишуть ґ як г."""
    return [word[:i] + "ґ" + word[i + 1:] for i, c in enumerate(word) if c == "г"]


@lru_cache(maxsize=1)
def _associations() -> dict[str, list[str]]:
    """{загадане: [асоціації, найближча перша]} із data/associations.txt."""
    out: dict[str, list[str]] = {}
    path = DATA / "associations.txt"
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        key, _, rest = line.partition(":")
        out[_norm(key)] = [_norm(w) for w in rest.split()]
    return out


def anchors_for(secret: str) -> list[str]:
    """Асоціації до слова у формах, які знає гра, без повторів."""
    raw = _associations().get(secret, [])
    if not raw:
        return []
    out: list[str] = []
    for w, (lem, tag) in zip(raw, lemmas(raw)):
        if not is_known(w) and tag is not None and tag.POS in {"VERB", "INFN"}:
            continue  # "протяг" без вектора звівся б до дієслова "протягти"
        # слово як є важливіше за лему: "ковзани" pymorphy3 зводить до "ковзан"
        w = next((base_word(c) for c in (w, lem) if is_known(base_word(c))), None)
        if w and w != secret and w not in out:
            out.append(w)
    return out


@lru_cache(maxsize=1)
def _graph() -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """(загадане -> асоціації, асоціація -> загадані) для всіх слів."""
    path = DATA / "anchors.json"  # готує build_data.py, щоб не рахувати при старті
    if path.exists():
        fwd = json.loads(path.read_text(encoding="utf-8"))
    else:
        fwd = {w: anchors_for(w) for w in _associations()}
    back: dict[str, list[str]] = {}
    for w, near in fwd.items():
        for a in near:
            back.setdefault(a, []).append(w)
    return fwd, back


@lru_cache(maxsize=1)
def _axes() -> tuple[np.ndarray, np.ndarray]:
    """(середній вектор, головні осі) — те, що спільне в усіх слів.

    Ці напрямки не несуть змісту, але через них чужі слова виглядають
    схожими; без них рейтинг чистіший. Готує build_data.py.
    """
    m = np.load(DATA / "axes.npy")
    return m[0], m[1:]


def _clean(matrix: np.ndarray) -> np.ndarray:
    """Вектори без спільної для всіх слів частини, знову одиничні."""
    mean, axes = _axes()
    x = matrix.astype(np.float32) - mean
    x -= (x @ axes.T) @ axes
    return x / np.linalg.norm(x, axis=1, keepdims=True)


@lru_cache(maxsize=1)
def _hub() -> np.ndarray:
    """Штраф кожного слова з data/words.txt: "близьке до всього" + рідкість."""
    return np.load(DATA / "hub.npy")


def _rhymes(a: str, b: str) -> bool:
    """Спільне закінчення з 3 літер: "брова" / "корова"."""
    return len(a) >= 3 and len(b) >= 3 and a[-3:] == b[-3:]


def _word_list(name: str) -> list[str]:
    return [
        w.strip()
        for w in (DATA / name).read_text(encoding="utf-8").splitlines()
        if w.strip() and not w.startswith("#")
    ]


def load_secret_words() -> list[str]:
    return _word_list("secret_words.txt")


def load_festive_words() -> list[str]:
    """Новорічний набір: грає лише у свята (див. is_festive) і в дуелях."""
    return _word_list("festive_words.txt")


def is_festive(day: date) -> bool:
    """Від Святвечора до Водохреща."""
    return (day.month, day.day) >= (12, 24) or (day.month, day.day) <= (1, 6)


def closeness(rank: int, total: int) -> float:
    """Близькість від 0 до 1. Шкала логарифмічна: різниця між 5 і 50 важить
    більше, ніж між 5000 і 5050."""
    return max(0.0, min(1.0, 1 - math.log(max(rank, 1)) / math.log(max(total, 2))))


def daily_secret(day: date | None = None, round_no: int = 0) -> str:
    """Детерміноване слово дня — обидва гравці отримують однакове.

    round_no — номер раунду за день (0 — перше слово, далі /newword).
    Слова раундів одного дня не повторюються.

    Залежить від SECRET_SALT із .env: без неї слово можна вирахувати
    з публічного репозиторію.
    """
    day = day or date.today()
    words = load_secret_words()
    salt = os.getenv("SECRET_SALT", "").encode()
    used: set[str] = set()
    for n in range(round_no + 1):
        key = day.isoformat() if n == 0 else f"{day.isoformat()}#{n}"
        h = hmac.new(salt, key.encode(), hashlib.sha256).hexdigest()
        i = int(h, 16) % len(words)
        while words[i] in used:
            i = (i + 1) % len(words)
        used.add(words[i])
    return words[i]


def pick_secret(key: str, history: list[str], festive: bool = False) -> str:
    """Слово для раунду key, якого ще не було в history (старі — першими).

    festive=True бере слово з новорічного набору, поки там є невживані.

    daily_secret() дивився лише на свій день, і за кілька тижнів слова
    почали повторюватись. Тепер обираємо з невживаних, а коли всі вже були,
    — з тих, що грались найдавніше (поза останньою половиною списку).
    """
    used = set(history)
    words = load_festive_words() if festive else []
    if all(w in used for w in words):
        words = load_secret_words()
    if all(w in used for w in words):
        used = set(history[-(len(words) // 2):])
    left = [w for w in words if w not in used]
    salt = os.getenv("SECRET_SALT", "").encode()
    h = hmac.new(salt, key.encode(), hashlib.sha256).hexdigest()
    return left[int(h, 16) % len(left)]


@dataclass
class Guess:
    word: str          # як ввів гравець
    lemma: str         # початкова форма
    rank: int          # позиція (1 = вгадано)
    similarity: float  # косинусна схожість [-1, 1]

    @property
    def emoji(self) -> str:
        return rank_emoji(self.rank)

    @property
    def is_win(self) -> bool:
        return self.rank == 1


def rank_emoji(rank: int) -> str:
    if rank == 1:
        return "🐞"
    if rank <= HOT:
        return "🔥"
    if rank <= GREEN:
        return "🟢"
    if rank <= YELLOW:
        return "🟡"
    return "🔴"


class Game:
    """Рейтинг усіх слів словника відносно одного загаданого слова.

    Оцінка слова складається з чотирьох частин:
      * схожість із загаданим словом (fastText): знаходить слова того самого
        типу — "лікар" -> "хірург", "терапевт";
      * схожість з асоціаціями з data/associations.txt: знаходить пов'язані
        за змістом — "брова" -> "око", "вія", "лоб";
      * граф асоціацій: списки інших загаданих слів підказують зв'язки, яких
        вектори не бачать — "зошит" і "парта" зустрічаються біля "школа";
      * штраф словам, що близькі до всього підряд, і рідкісним.
    Самі асоціації отримують надбавку, тож відкривають рейтинг.
    """

    def __init__(self, secret: str, vocab_path: Path | None = None):
        self.secret = lemma(secret)
        if not is_known(self.secret) and is_known(_norm(secret)):
            self.secret = _norm(secret)
        self._secret_vec = _clean(_vector(self.secret)[None, :])[0]

        self.anchors = anchors_for(self.secret)
        n = len(self.anchors)
        hi, lo = ASSOC_BONUS
        self._bonus = {
            w: hi - (hi - lo) * i / max(1, n - 1) for i, w in enumerate(self.anchors)
        }
        self._linked = self._links()
        self._anchor_mat = (
            _clean(np.vstack([_vector(w) for w in self.anchors])) if n else None
        )

        vocab_path = vocab_path or (DATA / "vocab.txt")
        # dict.fromkeys — прибирає дублікати, зберігаючи порядок
        vocab = list(dict.fromkeys(
            w.strip()
            for w in vocab_path.read_text(encoding="utf-8").splitlines()
            if w.strip() and w.strip() != self.secret and is_known(w.strip())
            # "чемоданчик" не займає місця в рейтингу: це той самий "чемодан"
            and w.strip() not in _aliases()
        ))
        # асоціації поза частотним словником теж мають місце в рейтингу
        vocab += [w for w in self.anchors if w not in set(vocab)]
        self.vocab = vocab
        self._index = {w: i for i, w in enumerate(vocab)}

        index, vectors = _vectors()
        matrix = vectors[[index[w] for w in vocab]].astype(np.float32)
        self._vocab_sims = self._scores(vocab, matrix)
        # слова від найближчого до найдальшого
        self._order = np.argsort(-self._vocab_sims, kind="stable")

    def _links(self) -> dict[str, float]:
        """Надбавки словам, пов'язаним через списки асоціацій інших слів."""
        fwd, back = _graph()
        shared: Counter[str] = Counter()
        second: Counter[str] = Counter()
        for a in [self.secret, *self.anchors]:
            shared.update(back.get(a, []))
        for a in self.anchors:
            second.update(fwd.get(a, []))
        out: Counter[str] = Counter()
        for w in back.get(self.secret, []):
            out[w] += G_REVERSE
        for w, c in shared.items():
            out[w] += G_SHARED * min(c, G_MAX)
        for w, c in second.items():
            out[w] += G_SECOND * min(c, G_MAX)
        out.pop(self.secret, None)
        return dict(out)

    def _scores(self, words: list[str], matrix: np.ndarray) -> np.ndarray:
        """Оцінка близькості кожного слова до загаданого (більше — ближче)."""
        index = _vectors()[0]
        matrix = _clean(matrix)
        score = matrix @ self._secret_vec
        if self._anchor_mat is not None:
            sims = matrix @ self._anchor_mat.T
            k = min(ASSOC_TOP, sims.shape[1])
            # середнє з k найближчих асоціацій: слово має бути поруч із кількома
            assoc = np.sort(sims, axis=1)[:, -k:].mean(axis=1)
            score = W_BASE * score + W_ASSOC * assoc
        score = score - _hub()[[index[w] for w in words]]
        for i, w in enumerate(words):
            score[i] += self._linked.get(w, 0.0)
            if w in self._bonus:
                score[i] += self._bonus[w]
            elif w not in self._linked and _rhymes(w, self.secret):
                score[i] -= RHYME_PENALTY
        return score

    def resolve(self, word: str) -> str | None:
        """Лема здогадки, яку знає гра, або None ("теремоек")."""
        w = _norm(word)
        # неоднозначна форма, що може бути загаданим словом, — це воно:
        # "роботи" і від "робота", і від "робот"
        if any(p.normal_form == self.secret for p in _morph().parse(w)):
            return self.secret
        # сама форма — для слів лише у множині: "сани" pymorphy3 зводить до "сан"
        candidates = [lemma(word), w]
        for v in _g_variants(w):
            candidates += [lemma(v), v]
        for c in candidates:
            c = base_word(c)
            if c == self.secret or is_known(c):
                return c
        return None

    def guess(self, word: str) -> Guess | None:
        """None — слова немає у словнику гри."""
        lem = self.resolve(word)
        if lem is None:
            return None
        if lem == self.secret:
            return Guess(word=word, lemma=self.secret, rank=1, similarity=1.0)
        idx = self._index.get(lem)
        if idx is not None:
            # беремо вже пораховане число: окремий розрахунок відрізняється
            # в останніх знаках, і слово могло "обігнати саме себе"
            sim = float(self._vocab_sims[idx])
        else:
            sim = float(self._scores([lem], _vector(lem)[None, :])[0])
        # +2: 1 — саме загадане слово, 1 — переводимо кількість ближчих у позицію
        rank = int(np.sum(self._vocab_sims > sim)) + 2
        return Guess(word=word, lemma=lem, rank=rank, similarity=sim)

    @property
    def vocab_size(self) -> int:
        return len(self.vocab) + 1

    def top(self, n: int = 10) -> list[str]:
        """n найближчих слів (позиції 2, 3, ...) — показуємо після гри."""
        return [self.vocab[i] for i in self._order[:n]]

    def word_at(self, rank: int) -> str:
        """Слово на позиції rank (2 — найближче до загаданого)."""
        return self.vocab[self._order[rank - 2]]
