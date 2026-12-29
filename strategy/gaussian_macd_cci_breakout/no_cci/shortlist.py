"""Select and document full-sample leaders, controls and chronological checks."""

import csv
import json
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
OLD = HERE.parent / "five_year/results"
params = "tf period poles mult fast slow di adx rr stop".split()
original = "interval gaussian_period gaussian_poles gaussian_multiplier macd_fast macd_slow di_min adx_min reward_risk min_stop_pct".split()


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

    balance = best("兼顾胜率与收益", [r for r in rows if r["wr"] >= 54 and r["years"] >= 4])
    annual = best("五个年度均盈利 · 净利最高", [r for r in rows if r["years"] == 5])
    winner = best("五年净利最高")
    best("五年胜率最高", rows, "wr")
    best("30 分钟胜率最高", [r for r in rows if r["tf"] == "30m"], "wr")
    best("1.414 倍通道 · 胜率至少 54%", [r for r in rows if r["wr"] >= 54 and r["mult"] == 1.414])
    best("15 分钟净利最高", [r for r in rows if r["tf"] == "15m"])
    best("1 小时 · DI 与 ADX 均开启时净利最高", [r for r in rows if r["tf"] == "1h" and r["di"] and r["adx"]])
    best(
        "DI 与 ADX 均开启 · 五年均盈利且胜率至少 50%",
        [r for r in rows if r["di"] and r["adx"] and r["years"] == 5 and r["wr"] >= 50],
    )
    best("前四年净利最高", rows, "train_net")
    best("前四年胜率最高", rows, "train_wr")
    paired = []
    for r in [balance, annual, winner]:
        for d in (0, r["di"]):
            for a in (0, r["adx"]):
                cfg = dict(r, di=d, adx=a)
                t = by_params[tuple(cfg[k] for k in params)]
                paired.append(dict(parent_id=r["id"], **t))
    export("filters.csv", paired)
    controls = []
    for old in json.loads((OLD / "details.json").read_text()):
        x = old["config"]
        assert x["cci_period"] == 20 and x["cci_limit"] == 200 and x["max_stop_pct"] == 8
        r = by_params[tuple(x[k] for k in original)]
        t = old["main"]
        choose(r, "原第 " + old["id"] + " 组 · 改用通道加码")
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
