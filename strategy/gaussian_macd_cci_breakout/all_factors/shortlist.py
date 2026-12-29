"""Paired effects, chronological checks and cases for full-ledger validation."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
PREV = HERE.parent / "no_dmi/results"
OLD = HERE.parent / "five_year/results"
AXES = "tf period poles mult fast slow cci limit rr stop".split()
METRICS = "net wr dd years trades".split()


def save(name, df):
    df.to_csv(OUT / (name + ".csv"), index=False, encoding="utf-8-sig")


def summarize():
    df = pd.read_csv(OUT / "grid.csv", float_precision="round_trip")
    df.index = df.id
    base = pd.read_csv(PREV / "grid.csv", float_precision="round_trip").set_index("id")
    assert len(df) == 419904 and len(base) == 46656
    assert df.id.is_unique and df.trades.min() > 0
    assert np.array_equal(df.id, np.arange(1, len(df) + 1))
    assert (df.di > 0).all() and (df.adx > 0).all()
    assert not df.duplicated(["base_id", "di", "adx"]).any()
    assert not base.duplicated(AXES).any()
    for col in AXES:
        assert np.array_equal(df[col], base[col].to_numpy()[df.base_id.to_numpy() - 1])

    def combined(x, prior=base):
        return x.join(prior[METRICS].add_prefix("prev_"), on="base_id").assign(
            d_net=lambda v: v.net - v.prev_net,
            d_wr=lambda v: v.wr - v.prev_wr,
            d_dd=lambda v: v.dd - v.prev_dd,
        )

    def pair_stats(x):
        merged = combined(x)
        return dict(
            n=len(x),
            profitable=int((x.net > 0).sum()),
            all_years=int((x.years == 5).sum()),
            win_rate_50_all_years=int(((x.years == 5) & (x.wr >= 50)).sum()),
            improve_net=int((merged.d_net > 0).sum()),
            improve_wr=int((merged.d_wr > 0).sum()),
            improve_both=int(((merged.d_net > 0) & (merged.d_wr > 0)).sum()),
            improve_all=int(
                ((merged.d_net > 0) & (merged.d_wr > 0) & (merged.d_dd < 0)).sum()
            ),
            median_d_net=merged.d_net.median(),
            median_d_wr=merged.d_wr.median(),
            median_d_dd=merged.d_dd.median(),
            median_net=x.net.median(),
            median_trades=x.trades.median(),
        )

    stats = [
        dict(di=d, adx=a, **pair_stats(x)) for (d, a), x in df.groupby(["di", "adx"])
    ]
    save("paired", pd.DataFrame(stats))
    print("All", pair_stats(df))
    print("By pair", pd.DataFrame(stats).to_string(index=False))
    print(
        "By tf",
        df.groupby("tf").agg(
            {"net": ["max", lambda x: (x > 0).sum()], "wr": "max", "trades": "min"}
        ),
    )
    selected = {}

    def choose(r, label):
        n = int(r["id"])
        if n not in selected:
            selected[n] = dict(label=label, **r.to_dict())
        return n

    def best(cases, label, rank="net"):
        if len(cases):
            row = cases.loc[cases[rank].idxmax()]
            return choose(row, label)

    yearly = df[df.years == 5]
    best(yearly[yearly.wr >= 50], "五年均盈利且胜率 ≥ 50% · 净利最高")
    best(df, "净利最高")
    best(df, "胜率最高", "wr")
    best(yearly, "五年均盈利 · 净利最高")
    best(df[df.wr >= 50], "胜率 ≥ 50% · 净利最高")
    best(yearly[yearly.net > 0], "五年均盈利 · 胜率最高", "wr")
    best(df[(df.dd <= 15) & (df.wr >= 54)], "回撤 ≤ 15% 且胜率 ≥ 54% · 净利最高")
    best(yearly[yearly.wr >= 55], "五年均盈利且胜率 ≥ 55% · 净利最高")
    for tf in ("15m", "30m", "1h"):
        parts = df[df.tf == tf]
        best(parts, tf + " 净利最高")
        best(parts, tf + " 胜率最高", "wr")
        best(
            parts[(parts.wr >= 50) & (parts.years == 5)],
            tf + " 五年均盈利且胜率 ≥ 50% · 净利最高",
        )
    validation = {}
    for key, label in [("net", "净利"), ("wr", "胜率")]:
        train = df.nlargest(50, "train_" + key)
        save("train_" + key + "-top50", train)
        best(train, "前四年" + label + "最高", "train_" + key)
        validation[key] = [
            int((train.test_net > 0).sum()),
            float(train.test_net.median()),
            float(train.iloc[0].test_net),
        ]
    print("Validation", validation)
    oldrows = []
    old_params = "interval gaussian_period gaussian_poles gaussian_multiplier macd_fast macd_slow cci_period cci_limit reward_risk min_stop_pct di_min adx_min".split()
    for case in json.loads((OLD / "details.json").read_text()):
        matching = df
        for k, key in zip(AXES + ["di", "adx"], old_params):
            matching = matching[matching[k] == case["config"][key]]
        assert len(matching) == 1
        row = matching.iloc[0]
        for k, orig in (
            ("net", "net"),
            ("wr", "win_rate_pct"),
            ("dd", "max_drawdown_pct"),
            ("trades", "trades"),
            ("wins", "wins"),
        ):
            assert abs(row[k] - case["main"][orig]) < 1e-6, (
                case["id"],
                k,
                row[k],
                case["main"][orig],
            )
        assert abs(row.base_net - case["base"]["net"]) < 1e-6
        idx = choose(row, "初版全指标第 " + case["id"] + " 组")
        oldrows.append(
            dict(
                original_id=case["id"],
                original_net=case["main"]["net"],
                **selected[idx],
            )
        )
    save("previous", combined(pd.DataFrame(oldrows)))
    last = []
    for n in (30824, 28521, 30670, 30847, 30356):
        x = df[df.base_id == n].sort_values("net", ascending=False)
        best(x, f"上轮 {n} · 恢复 DI 与 ADX 后净利最高")
        last.append(combined(x))
    save("last-round", pd.concat(last))
    alt = []
    for t in json.loads((HERE.parent / "no_cci/results/selected.json").read_text()):
        if t["id"] not in (21790, 23831):
            continue
        x = df
        for k in AXES + ["di", "adx"]:
            if k not in ("cci", "limit"):
                x = x[x[k] == t[k]]
        assert len(x) == 16
        alt.append(
            x.assign(
                no_cci_id=t["id"],
                no_cci_net=t["net"],
                no_cci_wr=t["wr"],
                no_cci_dd=t["dd"],
            )
        )
        best(x, f"原无 CCI 组 {t['id']} · 加回 CCI 的净利最高组")
    save("no-cci", pd.concat(alt))
    selected_df = pd.DataFrame(selected.values())
    save("selected", combined(selected_df))
    (OUT / "selected.json").write_text(
        json.dumps(
            list(selected.values()), ensure_ascii=False, allow_nan=False, indent=2
        )
    )
    print(
        combined(selected_df)[
            [
                "id",
                "label",
                *AXES,
                "di",
                "adx",
                "trades",
                "wr",
                "net",
                "dd",
                "years",
                "mw",
                "ml",
                "open",
                "test_net",
                "prev_net",
                "prev_wr",
                "prev_dd",
            ]
        ]
        .round(2)
        .to_string(index=False)
    )
    # Compare one changed parameter per run. Fast and slow are a single MACD pair.
    axes = [k for k in AXES + ["di", "adx"] if k not in ("slow", "tf")]
    peers = []
    for n in list(selected)[:8]:
        ref = df.loc[n]
        mismatch = df[axes].ne(ref[axes]).sum(axis=1)
        r = df[(df.tf == ref.tf) & (mismatch == 1)]
        peers.append(
            r.assign(parent_id=n, changed=r[axes].ne(ref[axes]).idxmax(axis=1))
        )
    save("sensitivity", pd.concat(peers))
    (OUT / "stats.json").write_text(
        json.dumps(
            dict(
                total=pair_stats(df),
                validation=validation,
                unique=int(
                    df.drop_duplicates(
                        ["net", "trades", "wr", "dd", "y1", "y2", "y3", "y4", "y5"]
                    ).shape[0]
                ),
            ),
            indent=2,
            default=float,
        )
    )


if __name__ == "__main__":
    summarize()
