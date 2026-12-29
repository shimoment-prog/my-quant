"""Publish an offline five-year dashboard and a separate Archify explainer."""

from pathlib import Path
import json
import subprocess
from export import OUT, dump, export


def money(value):
    return f"{value:+,.2f}"


def pct(value):
    return f"{value:.2f}%"


def table(labels, body):
    head = labels.split()
    assert all(len(r) == len(head) for r in body)
    return "\n".join("| " + " | ".join(map(str, row)) + " |" for row in [head, ["---"] * len(head), *body])


def publish(rows):
    results = []
    segments = []
    effects = []
    periods = []
    for row in rows:
        c = row["config"]
        n = row["id"]
        m, b = row["main"], row["base"]
        assert len(m["daily"]) == len(b["daily"]) == 1827
        name = f"{c['interval']} · {c['gaussian_period']} / {c['gaussian_poles']}"
        setting = f"{c['di_min']} / {c['adx_min']} / {c['min_stop_pct']}%"
        results.append(
            [
                n,
                name,
                f"{c['reward_risk']}R",
                setting,
                m["trades"],
                pct(m["win_rate_pct"]),
                money(m["net"]),
                pct(m["max_drawdown_pct"]),
                f"{m['win_streak']} / {m['loss_streak']}",
            ]
        )
        segments.append([n, *[money(s["net"]) for s in m["years"]], money(m["early"]["net"])])
        effects.append(
            [
                n,
                money(m["net"]),
                money(b["net"]),
                money(m["net"] - b["net"]),
                money(m["by_side"]["long"]["net_pnl"]),
                money(m["by_side"]["short"]["net_pnl"]),
                f"{m['profit_factor']:.3f}",
            ]
        )
        periods.append(
            [
                n,
                money(row["previous"]["final_equity"] - 10000),
                money(m["years"][-1]["net"]),
                m["open_trades"],
                money(m["net_pnl"]),
                money(m["net"] - m["net_pnl"]),
                f"{m['final_equity']:,.2f}",
            ]
        )
    fifth = rows[-1]["main"]
    fourth = rows[3]["main"]
    assert all(y["net"] > 0 for y in fifth["years"]) and all(r["main"]["net"] > 0 for r in rows)
    assert all(
        fifth["net"] > r["main"]["net"]
        and fifth["max_drawdown_pct"] < r["main"]["max_drawdown_pct"]
        and fifth["win_rate_pct"] > r["main"]["win_rate_pct"]
        for r in rows[:-1]
    )
    assert [r["main"]["early"]["net"] > 0 for r in rows] == [False, False, False, True, True]
    assert [len(r["main"]["unresolved"]) for r in rows] == [0, 1, 0, 0, 0]
    dump(
        "annual-05.csv",
        [["年度", "净盈亏"]]
        + [[y["begin"][:4] + "–" + y["end"][:4], round(y["net"], 2)] for y in fifth["years"]],
    )
    doc = f"""# ETH 顺势突破加码 · 五组参数在五年里表现如何？ {{#gaussian-five}}

**第 05 组净赚 {money(fifth["net"])} USDT，五个年度都盈利。** 这组采用 1 小时 K 线、高斯 100 周期 4 极、1R 止盈，顺向 DI 差至少 10 点，ADX14 大于 30，参考止损距离至少 0.3% 且小于 8%。

- 它在五组中净额最高、胜率最高、回撤最小。{fifth["trades"]} 笔已平仓交易中有 {fifth["wins"]} 笔盈利，净胜率 {pct(fifth["win_rate_pct"])}，最大回撤 {pct(fifth["max_drawdown_pct"])}，最长连亏 {fifth["loss_streak"]} 笔。
- 第 01 至 03 组到最后一年才扭转前四年的合计亏损。第 04 组五年盈利中有 {pct(fourth["years"][4]["net"] / fourth["net"] * 100)} 来自最后一年。

@answer scope="币安 ETHUSDT 永续 · 2021-12-22 至 2026-12-22 · 北京时间 · 固定原五组参数"
@meta locale=zh-CN style=clean
@source bars title="币安 ETHUSDT 永续成交 K 线" url=https://data.binance.vision/?prefix=data/futures/um/monthly/klines/ETHUSDT/15m/
@source marks title="币安 ETHUSDT 永续标记价 K 线" url=https://data.binance.vision/?prefix=data/futures/um/monthly/markPriceKlines/ETHUSDT/15m/

## 五组的收益和风险 {{#outcomes span=12}}

保留上次报告的顺序。各组止损距离均严格小于 8%。过滤列依次为顺向 DI 差下限、ADX 严格下限、止损距离下限。金额单位为 USDT，净额为期末权益减去本金，胜率按已平仓交易的净盈亏计算。

{table("组号 K线·周期/极点 目标 过滤 平仓 胜率 五年净额 最大回撤 连赢/连亏", results)}

## 五年利润来自哪几年？ {{#periods span=12}}

以每年 12 月 22 日 00:00 划分每个完整年度。采用连续账户权益的变动额，保留跨年持仓和加码状态。最后一年参与过选参，较早的四年可以帮助检查历史表现，未来稳定性仍需用新数据验证。

{table("组号 2021–22 2022–23 2023–24 2024–25 2025–26 前四年合计", segments)}

@chart type=bar data=annual-05.csv x=年度 y=净盈亏 title="第 05 组每个年度的净盈亏（USDT）"

第 05 组最弱的一年仍赚 {money(min(y["net"] for y in fifth["years"]))}。其余四组的五年最大回撤都超过 40%。回撤从此前权益高点开始计算，取各自图表周期收盘时的标记价权益，盘中可能更深。

## 加码对结果有何影响？ {{#addons span=12}}

独立运行一套只做首单的账户。差额为含加码的期末权益减去只做首单的期末权益。由于同一时间只持有一笔仓位，加码也可能改变之后的首单机会。多空分项和利润因子只统计含加码版本的已平仓交易。

{table("组号 含加码 仅首单 差额 多单净额 空单净额 利润因子", effects)}

第 05 组有 {fifth["additions"]["trades"]} 笔已平仓的加码交易，合计 {money(fifth["additions"]["net_pnl"])}。加码账户比首单账户多赚 {money(fifth["net"] - rows[-1]["base"]["net"])}。第 01 组只做首单的收益更高。

## 为什么最后一年与上次报告不同？ {{#consistency span=12}}

上次从 2025 年 12 月 22 日空仓启动，独立预热 14 天。本次沿用前四年的仓位、指标和趋势状态。两次的最后一年行情相同，交易路径可能不同。期末持仓贡献已经扣除入场手续费和已发生的资金费。

{table("组号 上次独立一年 连续最后一年 期末持仓数 五年已平净额 期末持仓贡献 期末权益", periods)}

## 规则与数据 {{#method span=12}}

- 北京时间 2021-12-22 00:00 至 2026-12-22 00:00，结束时刻不含，另取 14 天预热。原生 15 分钟成交与标记价各 175,296 根，合成 87,648 根 30 分钟与 43,824 根 1 小时 K 线。标记价月档缺口由日档补充，2023 年 11 月 10 日的三根异常标记价通过 1 分钟标记价重建。[](source:bars) [](source:marks)
- 高斯通道倍数 1.414。多单要求中轨上升，阳线收盘突破上轨，DIF 为正且上升，CCI 在 (0, 200] 内且上升。空单反向。DIF 用 EMA12 减 EMA26，CCI 用 20，DMI 与 ADX 用 Wilder 14。多单顺向差为 +DI 减 −DI，空单相反。
- 首单止损固定在中轨，后续同向再入场的止损固定在同侧外轨。关键 K 收盘为目标计算基准，止损按最小价格单位向外取整。平仓后趋势延续，先出现同向 CCI 极值再找下一根合格 K 线。每段趋势最多加码三次，加码止损后结束本轮。
- 每组独立本金 10,000 USDT，每笔固定目标保证金 400 USDT，10 倍杠杆。单边手续费 0.05%，进场和止损各计 2 个基点不利滑点，止盈按目标价成交。5,478 个结算时点采用历史资金费率，其中 2,036 个早期结算标记价按同一时点的 15 分钟标记价开盘价估算。
- 同根双触发以 1 分钟成交价复核。第 02 组有一笔在同一分钟内仍无法辨明先后，按止损优先结算。未模拟盘口深度、实际延迟、强平或保证金追加。8% 的距离限制无法排除跳空与强平风险。
"""
    (OUT / "candidate.archify.md").write_text(doc)
    cmd = [
        "node",
        str(Path.home() / ".agents/skills/archify/bin/archify.mjs"),
        "finalize",
        "explainer",
        "candidate.archify.md",
        "report.html",
        "--json",
    ]
    res = subprocess.run(cmd, cwd=OUT, capture_output=True, text=True)
    if not res.stdout:
        raise RuntimeError(res.stderr)
    receipt = json.loads(res.stdout)
    print(receipt["ok"], str(receipt.get("diagnostics"))[:1400])
    assert (
        receipt["ok"]
        and not json.loads((OUT / "report.finalize.json").read_text())["update"]["noticeRequired"]
    )
    template = (OUT.parent / "index.html.in").read_text()
    (OUT / "index.html").write_text(
        template.replace("__DATA__", json.dumps(rows, ensure_ascii=False, separators=(",", ":")))
    )


if __name__ == "__main__":
    rows = json.loads((OUT / "details.json").read_text())
    export(rows)
    publish(rows)
