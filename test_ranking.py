"""Чи логічний порядок слів: вимірювання, а не враження.

Ховаємо від рушія половину асоціацій загаданого слова й дивимось, на які
позиції він ставить сховані. Людина вважає їх близькими, тож добрий рейтинг
має підняти їх нагору сам. Запускай після зміни ваг в engine.py.
"""
import random

import numpy as np

import engine

SAMPLE = 200

rng = random.Random(1)
secrets = [w for w in engine.load_secret_words() if len(engine.anchors_for(w)) >= 10]
real = engine.anchors_for
ranks = []
for secret in rng.sample(secrets, SAMPLE):
    near = real(secret)
    hidden = set(rng.sample(near, len(near) // 2))
    engine.anchors_for = lambda s: [w for w in near if w not in hidden]
    game = engine.Game(secret)
    ranks += [game.guess(w).rank for w in hidden]
engine.anchors_for = real

ranks = np.array(ranks)
print(f"сховані асоціації: медіана {np.median(ranks):.0f}, "
      f"у топ-30 {np.mean(ranks <= 30):.0%}, у топ-100 {np.mean(ranks <= 100):.0%}")
assert np.median(ranks) <= 25 and np.mean(ranks <= 100) >= 0.75
