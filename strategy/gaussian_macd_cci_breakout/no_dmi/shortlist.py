"""Select and document full-sample leaders, controls and chronological checks."""

import csv
import json
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
OLD = HERE.parent / "five_year/results"
params = "tf period poles mult fast slow cci limit rr stop".split()
original = "interval gaussian_period gaussian_poles gaussian_multiplier macd_fast macd_slow cci_period cci_limit reward_risk min_stop_pct".split()


def export(name, rows):
    with (OUT / name).open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main():
    rows = json.loads((OUT / "grid.json").read_text())
    chosen = {}
    by_params = {tuple(r[k] for k in params): r for r in rows}
    assert len(by_params) == len(rows) == 46656

    def choose(r, label):
        if r["id"] not in chosen:
            chosen[r["id"]] = dict(label=label, **r)

    def best(label, subset=rows, k="net"):
        r = max(subset, key=lambda z: (z[k], z["net"], z["wr"]))
        choose(r, label)
        return r

    champ = best("胜率最高", rows, "wr")
    balanced = best(
        "五年均盈利 · 胜率 ≥ 50% 中净利最高",
        [r for r in rows if r["years"] == 5 and r["wr"] >= 50],
    )
    annual = best("五年均盈利 · 净利最高", [r for r in rows if r["years"] == 5])
    winner = best("净利最高")
    best("胜率 ≥ 50% 中净利最高", [r for r in rows if r["wr"] >= 50])
    best(
        "胜率 ≥ 54% 且至少四年盈利中净利最高",
        [r for r in rows if r["wr"] >= 54 and r["years"] >= 4],
    )
    for tf, title in (("15m", "15 分钟"), ("1h", "1 小时")):
        subset = [r for r in rows if r["tf"] == tf]
        best(title + "净利最高", subset)
        best(title + "胜率最高", subset, "wr")
        best(title + "五年均盈利中净利最高", [r for r in subset if r["years"] == 5])
    best("前四年净利最高", rows, "train_net")
    best("前四年胜率最高", rows, "train_wr")
    best(
        "原始 CCI 20 ±200 中净利最高",
        [r for r in rows if r["cci"] == 20 and r["limit"] == 200],
    )

    def match(r, **kwargs):
        updated = {**r, **kwargs}
        return by_params[tuple(updated[k] for k in params)]

    # Predefined one-parameter variations, including all three risk targets.
    sensitivity = []
    for r in (champ, balanced, annual, winner):
        for k in ("period", "poles", "mult", "fast", "cci", "limit", "rr", "stop"):
            for v in sorted({x[k] for x in rows}):
                if v == r[k]:
                    continue
                alt = {k: v}
                if k == "fast":
                    alt["slow"] = {8: 21, 12: 26, 19: 39}[v]
                trial = match(r, **alt)
                sensitivity.append(
                    dict(
                        parent_id=r["id"],
                        changed=k,
                        delta_net=trial["net"] - r["net"],
                        **trial,
                    )
                )
    export("sensitivity.csv", sensitivity)
    effects = []
    for rr in (1, 1.5, 2):
        for stop in (0.3, 0.5, 0.8):
            case = match(champ, rr=rr, stop=stop)
            effects.append(case)
            if stop == champ["stop"]:
                choose(case, f"胜率最高组改为 {rr}R")
    export("exits.csv", effects)
    # Same remaining axes as the prior two highlighted no-CCI cases.
    comparisons = []
    prev = json.loads((HERE.parent / "no_cci/results/selected.json").read_text())
    for old in prev:
        if old["id"] not in (21790, 23831):
            continue
        case = match(old, cci=20, limit=200)
        choose(case, f"上轮 {old['id']} · 换用 CCI 20 ±200")
        comparisons.append(
            dict(
                previous_id=old["id"],
                previous_wr=old["wr"],
                previous_net=old["net"],
                previous_dd=old["dd"],
                **case,
            )
        )
    export("last-round.csv", comparisons)
    controls = []
    for old in json.loads((OLD / "details.json").read_text()):
        x = old["config"]
        assert (
            x["cci_period"] == 20 and x["cci_limit"] == 200 and x["max_stop_pct"] == 8
        )
        r = by_params[tuple(x[k] for k in original)]
        t = old["main"]
        choose(r, "原第 " + old["id"] + " 组 · 关闭 DMI 与 ADX")
        controls.append(
            dict(
                previous_id=old["id"],
                **{k: r[k] for k in ["id"] + params},
                previous_net=t["net"],
                current_net=r["net"],
                difference=r["net"] - t["net"],
                previous_wr=t["win_rate_pct"],
                current_wr=r["wr"],
                previous_dd=t["max_drawdown_pct"],
                current_dd=r["dd"],
                previous_trades=t["trades"],
                current_trades=r["trades"],
                previous_first_only=old["base"]["net"],
                current_first_only=r["base_net"],
            )
        )
    export("previous.csv", controls)
    for k in ("train_net", "train_wr"):
        top = sorted(rows, key=lambda r: -r[k])[:50]
        export(k + "-top50.csv", top)
        print(
            k,
            "top5 latest year",
            [(x["id"], round(x["test_net"], 2)) for x in top[:5]],
            "profitable of 50",
            sum(r["test_net"] > 0 for r in top),
            "median",
            median(r["test_net"] for r in top),
        )
    focus = list(chosen.values())
    for r in focus:
        print(r["id"], r["label"], round(r["net"], 2), round(r["wr"], 2))
    (OUT / "selected.json").write_text(json.dumps(focus, ensure_ascii=False, indent=2))
    export("selected.csv", focus)


if __name__ == "__main__":
    main()
