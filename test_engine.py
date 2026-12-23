import time
import engine

t = time.time()
g = engine.Game("кіт")
print(f"load+rank: {time.time()-t:.1f}s, vocab={g.vocab_size}")
for w in ["кіт", "котів", "кошеня", "собака", "тигр", "миша",
          "тварина", "молоко", "стіл", "податок", "демократія", "банан"]:
    r = g.guess(w)
    print(f"{r.emoji} {w:12} -> поз {r.rank:6}  sim {r.similarity:.3f}  лема={r.lemma}")
print("слово дня:", engine.daily_secret())

# позиція слова зі словника = його місце за схожістю (+1 за саме загадане)
import numpy as np
g = engine.Game("шоколад")
order = g._order
for k, i in enumerate(order[:200]):
    w = g.vocab[i]
    r = g.guess(w)
    assert r.lemma == w, f"{w} лематизується в {r.lemma}"
    assert r.rank == k + 2, f"{w}: позиція {r.rank}, очікували {k + 2}"
print("рейтинг узгоджений: OK")

# регресії: рейтинг за змістом, а не за римою; невідомі слова; лематизація
g = engine.Game("брова")
top = [g.vocab[i] for i in np.argsort(-g._vocab_sims)[:10]]
assert not any(engine._rhymes(w, "брова") for w in top), top
assert g.guess("обличчя").rank < 100 and g.guess("вдова").rank > 500
assert g.guess("теремоек") is None, "неіснуюче слово не має позиції"
assert g.guess("гудзик").rank == g.guess("ґудзик").rank
assert g.guess("пам’ять").lemma == g.guess("памʼять").lemma == "пам'ять"
for word, lem in [("сани", "сани"), ("окуляри", "окуляри"), ("коти", "кіт"),
                  ("люди", "людина"), ("ніж", "ніж"), ("брови", "брова")]:
    assert engine.lemma(word) == lem, f"{word} -> {engine.lemma(word)}, очікували {lem}"
assert engine.Game("сани").guess("сани").is_win
for w in engine.load_secret_words():
    assert engine.is_known(engine.lemma(w)), f"загадане «{w}» без вектора"
print("регресії: OK")

# зменшувальні й хибні форми — це основне слово, і в рейтингу їх немає
g = engine.Game("чемодан")
assert g.guess("чемоданчик").is_win
assert g.guess("валізка").lemma == "валіза"
assert engine.Game("кіт").guess("котик").is_win
assert g.guess("острови").lemma == "острів"
assert "чемоданчик" not in g.vocab and "котик" not in g.vocab
top = [g.vocab[i] for i in np.argsort(-g._vocab_sims)[:100]]
assert not {"чемоданчик", "валізка", "пальчик", "стільчик"} & set(top), top
print("зменшувальні: OK")

# асоціації: поруч мають стояти слова, які назвала б людина, а не лише
# слова того самого типу ("око" -> "брова", "вія"; "школа" -> "учень", "урок")
assoc = engine._associations()
for w in engine.load_secret_words():
    assert len(engine.anchors_for(engine.lemma(w)) or engine.anchors_for(w)) >= 8, \
        f"замало асоціацій до «{w}»"
for secret, near in [
    ("око", ["брова", "зір", "повіка", "сльоза"]),
    ("школа", ["учень", "вчитель", "урок", "парта"]),
    ("вікно", ["шибка", "підвіконня", "штора"]),
    ("ключ", ["замок", "двері"]),
    ("весна", ["квітень", "березень", "пролісок"]),
    ("гроші", ["гаманець", "зарплата", "монета"]),
]:
    g = engine.Game(secret)
    for w in near:
        assert g.guess(w).rank <= 30, f"{secret}: «{w}» на позиції {g.guess(w).rank}"
    assert g.guess("податок" if secret != "гроші" else "ведмідь").rank > 1000
    # топ-10 після гри: без відповіді, без повторів, без рим
    top = g.top(10)
    assert len(set(top)) == 10 and secret not in top
    assert [g.guess(w).rank for w in top] == list(range(2, 12)), top
print("асоціації: OK")

# новорічний набір: слова відомі, вгадуються, мають асоціації й не дублюють основні
festive = engine.load_festive_words()
assert len(festive) == len(set(festive)) and not set(festive) & set(engine.load_secret_words())
for w in festive:
    g = engine.Game(w)
    assert g.secret == w and g.guess(w).is_win, f"«{w}» не вгадується"
    assert len(g.anchors) >= 8, f"замало асоціацій до «{w}»"
from datetime import date
assert [engine.is_festive(date(2026, m, d)) for m, d in
        [(12, 23), (12, 24), (12, 31), (1, 1), (1, 6), (1, 7)]] == [
    False, True, True, True, True, False]
assert engine.pick_secret("k", [], festive=True) in festive
assert engine.pick_secret("k", festive, festive=True) in engine.load_secret_words()
print("новорічні: OK")
