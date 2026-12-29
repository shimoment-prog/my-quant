"""Compare with same-channel controls. Create all ledger exports after charts.py."""

import csv
from collections import Counter

from grid import ROOT, digest, read, write_csv, local, save
from sensitivity import CENTERS


def key(r):
    return tuple(r[k] for k in ("symbol", "case", "di", "adx"))


def prepare():
    rows = read(ROOT / "grid.json")
    extra = read(ROOT / "extra.json")
    base, main = rows[:12], rows[12:]
    assert len(main) == 420 and len(extra) == 20
    idx = {key(r): r for r in rows}
    assert len(idx) == len(rows)
    byid = {r["id"]: r for r in rows}
    paths = Counter((r["symbol"], r["case"], r["fingerprint"]) for r in main)
    for r in rows + extra:
        s, c, d, a = key(r)
        ref = idx[s, c, None, None]
        r.update(original=ref["net"], baseline=ref["review"], db=r["net"] - ref["net"])
        if not d:
            continue
        if "center" in r:
            center = byid[r["center"]]
            r.update(
                center_net=center["net"],
                offset=r["net"] - center["net"],
                identical=r["fingerprint"] == center["fingerprint"],
            )
            continue
        ref = idx[s, c, d, None]
        r.update(
            di_net=ref["net"],
            da=r["net"] - ref["net"],
            di_review=ref["review"],
            copies=paths[s, c, r["fingerprint"]],
            same=r["fingerprint"] == ref["fingerprint"],
        )
        candidates = [(s, c, d + 5, a), (s, c, d - 5, a)]
        if a:
            candidates.extend([(s, c, d, a + 5), (s, c, d, a - 5)])
        values = [idx[k]["net"] for k in candidates if k in idx]
        r.update(neighbors=len(values), positive=sum(x > 0 for x in values), low=min(values))
        r["better"] = bool(a and r["net"] > 0 and r["da"] > 0 and r["db"] > 0)
        r["pick"] = bool(
            r["better"] and r["closed"] >= 15 and r["ex2"] > 0 and r["low"] > 0 and not r["wide"]
        )
    assert {key(r) for r in main if r["pick"]} == set(CENTERS)
    assert sum(r["better"] for r in main) == 24 and sum(r["same"] for r in main if r["adx"]) == 37
    assert sum(r["net"] > 0 for r in main) == 174 and len(paths) == 350
    return base, main, extra, [idx[k] for k in CENTERS]


def collect():
    base, main, extra, focus = prepare()
    ledger = []
    columns = None
    for r in base + main + extra:
        page = ROOT / r["review"]
        folder = page.parent
        assert read(folder / "review.manifest.json")["artifact_sha256"] == digest(page), page
        assert read(folder / "backtest-report.finalize-summary.json")["ok"]
        assert not read(folder / "backtest-report.finalize.json")["update"]["noticeRequired"]
        f = ROOT / r["ledger"]
        if (folder.parent / "trade-ledger.csv").is_file():
            assert digest(f) == digest(folder.parent / "trade-ledger.csv")
        with f.open(encoding="utf-8-sig") as fp:
            data = csv.DictReader(fp)
            records = list(data)
            assert len(records) == r["closed"] + r["opened"]
            assert sum(t["Win/Loss（净）"] == "Win" for t in records) == r["wins"]
            assert sum(t["Win/Loss（净）"] == "Open" for t in records) == r["opened"]
            if not r["di"]:
                continue
            assert "DI 差（按交易方向）" in data.fieldnames and "ADX14" in data.fieldnames
            assert all(t["ADX14"] and t["DI 差（按交易方向）"] for t in records)
            if "center" not in r:
                if not columns:
                    columns = data.fieldnames
                assert data.fieldnames == columns
                for t in records:
                    ledger.append(
                        [r["id"], r["symbol"], r["channel"], r["di"], r["adx"] or "不限"]
                        + [t[h] for h in columns]
                    )
        result = read(folder.parent / "result.json")
        equity = result["equity"]
        middle = equity[len(equity) // 2 - 1]
        r.update(
            mid=local(middle["time"]),
            first=middle["equity"] - 10000,
            last=10000 + r["net"] - middle["equity"],
        )
        for t, record in zip(result["trades"], records):
            assert abs(float(record["DI 差（按交易方向）"]) - t["di_gap"]) <= 0.000051
            assert abs(float(record["ADX14"]) - t["adx"]) <= 0.000051
            assert abs(float(record["进场价"]) - t["entry_price"]) < 1e-6
            if t["status"] == "closed":
                assert abs(float(record["盈利（净）"]) - float(record["亏损（净）"]) - t["net_pnl"]) < 1e-6
        if r in focus or "center" in r:
            r["curve"] = [round(z["equity"] - 10000, 3) for z in equity[23::24]] + [round(r["net"], 3)]
        if r in focus:
            old = read((ROOT / r["di_review"]).parents[1] / "result.json")["trades"]

            def closed(seq):
                return {
                    (t["direction"], t["entry_time"], t["exit_bar_start"], t["net_pnl"])
                    for t in seq
                    if t["status"] == "closed"
                }

            prev, now = closed(old), closed(result["trades"])
            r.update(
                removed=len(prev - now),
                added=len(now - prev),
                skip_net=sum(t[-1] for t in prev - now),
                new_net=sum(t[-1] for t in now - prev),
                removed_win=sum(t[-1] > 0 for t in prev - now),
            )
            assert abs(r["da"] - r["new_net"] + r["skip_net"]) < 1e-6
            print(
                r["id"],
                *(
                    f"{k}={r[k]}"
                    for k in [
                        "removed",
                        "removed_win",
                        "skip_net",
                        "added",
                        "new_net",
                        "mid",
                        "last",
                        "wstreak",
                        "lstreak",
                        "maxstop",
                    ]
                ),
            )
    assert len(ledger) == 22245
    write_csv(
        "trades-all.csv", [["组合", "合约", "周期 / 橙 / 蓝", "反向DI上限", "ADX严格上限", *columns], *ledger]
    )
    print(len(ledger), "entries")
    fields = "id asset symbol channel di adx closed wins losses opened rate net settled dd original db di_net da wstreak lstreak fees worst maxstop wide over long short ex2 stress stress3 start end bars mid first last split1 split2 s1 s2 s3 positive neighbors low copies fingerprint pick center offset identical review ledger".split()
    header = "组合 品种 合约 通道参数 反向DI上限 ADX严格上限 平仓 赢 亏 持仓 净胜率% 期末净额 已平净额 收盘最大回撤% 原版净额 较原版 仅DI净额 较仅DI 连赢 连亏 手续费 最大单亏 最大止损距离% 止损距离≥10%笔数 毛亏超400笔数 已平多单净额 已平空单净额 去最大两笔盈利 额外单边1bp 额外单边3bp 开始_北京时间 截止_北京时间 小时数 中点 前半段 后半段 分界点一 分界点二 前1/3 中1/3 后1/3 相邻盈利组数 相邻总数 相邻最低净额 同通道同交易路径组数 交易路径标识 入围 补测中心 较补测中心 交易与中心相同 K线复盘 逐笔记录".split()
    assert len(fields) == len(header)

    def val(r, k):
        v = r.get(k)
        if k == "adx" and not v and r["di"]:
            return "不限"
        return round(v, 8) if isinstance(v, float) else v

    for name, seq in [("summary", main), ("baselines", base), ("sensitivity", extra)]:
        write_csv(
            name + ".csv",
            [header] + [[val(r, k) for k in fields] for r in sorted(seq, key=lambda r: -r["net"])],
        )
    save(ROOT / "comparisons.json", dict(main=main, base=base, extra=extra, picks=focus))


if __name__ == "__main__":
    collect()
