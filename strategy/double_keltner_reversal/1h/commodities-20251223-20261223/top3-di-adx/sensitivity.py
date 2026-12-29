"""Run +/-1 point replays separately from the predeclared 420 cases."""

from grid import ROOT, save, name, runner

CENTERS = [
    ("BZUSDT", "40-3-4", 15, 45),
    ("XAGUSDT", "40-3-4", 15, 55),
    ("XAGUSDT", "40-3-4", 30, 55),
    ("BZUSDT", "40-3-4", 25, 40),
    ("BZUSDT", "40-3-4", 20, 40),
]


def extra():
    return [
        dict(runner((s, c, d + i, a + j)), center=name(s, c, d, a), delta_di=i, delta_adx=j)
        for s, c, d, a in CENTERS
        for i, j in ((-1, 0), (1, 0), (0, -1), (0, 1))
    ]


if __name__ == "__main__":
    save(ROOT / "extra.json", extra())
