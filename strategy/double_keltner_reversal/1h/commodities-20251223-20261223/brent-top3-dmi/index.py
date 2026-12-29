"""Local navigation for 3 baselines and 15 DMI backtests."""

from publish import ROOT, base, main, rows, label, extra as nearby
from html.parser import HTMLParser


def cash(x):
    return f'<b class="{"pos" if x > 0 else "neg" if x < 0 else ""}">{x:+,.2f}</b>' if x else "—"


def line(r):
    old = base[r["tag"]]
    delta = r["net"] - old["net"]
    change = cash(delta) if delta else ("0.00" if r["limit"] else "—")
    attr = ' class="focus"' if r["limit"] == 15 else ""
    return f"""<tr{attr}><td><a href="{r["review"]}">{r["case"]}</a></td>
    <td>{label(r)}</td><td>{r["closed"]}</td><td>{r["wins"]} / {r["losses"]}</td>
    <td>{r["rate"]:.2f}%</td><td>{cash(r["net"])}</td><td>{change}</td>
    <td>{r["dd"]:.2f}%</td><td>{r["worstnet"]:.2f}</td><td>{r["wstreak"]} / {r["lstreak"]}</td><td>{r["opened"]}</td>
    <td><a href="{r["review"]}">K 线</a> · <a href="{r["review"]}#account-equity">资金</a> · <a href="{r["ledger"]}" download>CSV</a></td></tr>"""


def table(seq):
    return (
        '<div class="wrap"><table><thead><tr>'
        + "".join(
            "<th>" + h + "</th>"
            for h in [
                "周期 / 橙 / 蓝",
                "反向 DI",
                "平仓",
                "赢 / 亏",
                "净胜率",
                "期末净额",
                "较原版",
                "最大回撤",
                "最大单亏",
                "连赢 / 亏",
                "在仓",
                "逐笔复盘",
            ]
        )
        + "</tr></thead><tbody>"
        + "".join(line(r) for r in seq)
        + "</tbody></table></div>"
    )


def card(r):
    orig = base[r["tag"]]
    return f"""<a class="card" href="{r["review"]}"><div class="split"><strong>{r["case"]} · DI ≤ {r["limit"]}</strong><small>逐笔 K 线 ↗</small></div>
    <div class="amount">{cash(r["net"])} <small>USDT</small></div><p>原版 {orig["net"]:+.2f}　变化 {cash(r["net"] - orig["net"])}</p>
    <div class="split metric"><span>平仓 {r["closed"]} 笔</span><span>胜率 {r["rate"]:.2f}%</span><span>回撤 {r["dd"]:.2f}%</span></div></a>"""


style = """
:root{color-scheme:light dark;--bg:#f4f6f9;--paper:white;--ink:#132743;--dim:#56697d;--line:#dce3eb;--blue:#1553ab;--positive:#067153;--negative:#b32e43;--em:#edf5ff}
@media(prefers-color-scheme:dark){:root{--bg:#0c131e;--paper:#151f2e;--ink:#edf4ff;--dim:#b1bdce;--line:#2c3a4d;--blue:#90bdfd;--positive:#57d9ae;--negative:#fd92a2;--em:#192d44}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;font-variant-numeric:tabular-nums}
main{max-width:1350px;padding:34px;margin:auto}header,.split,nav{display:flex;align-items:center;gap:10px;justify-content:space-between;flex-wrap:wrap}
h1,h2,p{margin:0}h1{font-size:29px;letter-spacing:-.03em;margin:4px 0}h2{font-size:18px;margin:23px 0 10px}
small,p,th,footer{color:var(--dim)}small{font-size:13px}a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}nav{gap:15px;justify-content:flex-start}
.btn,.wrap,.card{background:var(--paper);border-radius:12px;border:1px solid var(--line)}.btn{padding:8px 14px;border-radius:8px}.pos{color:var(--positive)}.neg{color:var(--negative)}
.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}.card{padding:18px;color:var(--ink)}.card:hover{text-decoration:none;border-color:var(--blue)}strong{font-size:17px}.amount{font-size:26px;margin:10px 0 1px}.metric{padding-top:10px;border-top:1px solid var(--line);margin-top:12px}
.wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;white-space:nowrap;text-align:right}td,th{padding:11px 9px;border-bottom:1px solid var(--line)}th{font-size:13px;font-weight:500}
td:first-child,th:first-child{text-align:left;position:sticky;left:0;background:var(--paper)}
tr.focus, tr.focus td:first-child{background:var(--em)}tbody tr:hover{box-shadow:inset 3px 0 var(--blue)}
footer{font-size:13px;line-height:1.85;margin-top:19px}.note{margin:11px 0}select{font:inherit;background:var(--paper);color:var(--ink);padding:7px 10px;border:1px solid var(--line);border-radius:8px}
@media(max-width:780px){main{padding:15px}.cards{grid-template-columns:1fr}h1{font-size:24px}.card{padding:14px}.metric{margin-top:5px;padding-top:6px}.amount{margin-top:4px}}
"""
leaders = sorted(
    [max((r for r in rows if r["tag"] == key and r["limit"]), key=lambda r: r["net"]) for key in base],
    key=lambda r: -r["net"],
)
compare = [x for r in main for x in (base[r["tag"]], r)]
extra = sorted((r for r in rows if r["limit"]), key=lambda r: -r["net"])
html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>布伦特原油 BZUSDT · 双肯特纳与 DMI 对照</title><style>{style}</style></head>
<body><main>
<header><div><small>BINANCE　/　BZUSDT 永续　/　1 小时</small>
<h1>布伦特原油 · 双肯特纳逆势与 DMI 对照</h1>
<p>2026-04-13 09:00 至 2026-12-23 08:00 北京时间 · 合约历史不足一年 · 原 28 组按净盈亏取前三</p></div>
<nav><a href="../comparison.html">原 28 组</a><a class="btn" href="report.html">阅读分析报告 ↗</a></nav></header>
<h2>各通道在五档 DMI14 上限中净利润最高的组合</h2>
<div class="cards">{"".join(card(r) for r in leaders)}</div>
<h2>上限为 15 点时，三组胜率都提高，两组利润增加</h2>
{table(compare)}
<p class="note">30 / 2.5 / 3.5 在 15 点上限下净赚 510.05 USDT，较原版提高 305.23 USDT。多单贡献 497.99 USDT，空单贡献 12.06 USDT。<a href="report.html#direction">查看多空表现 ↗</a></p>
<nav><a href="trades-di15.csv" download>15 点组三份账单 ↓</a><a href="changes-di15.csv" download>与原账单的差异 ↓</a><a href="rejected-di15.csv" download>被拒绝的候选信号 ↓</a><a href="summary.csv" download>参数对照表（含补测）↓</a><a href="worst-loss.csv" download>各组最大亏损单 ↓</a></nav>
<div class="split"><h2>反向 DI 上限对照 · 15 组</h2><label>排序　<select id="sort"><option value="net">净盈亏从高到低</option><option value="rate">胜率从高到低</option><option value="dd">回撤从低到高</option></select></label></div>
<p class="note">15 组中有 12 组盈利，3 组超过各自原版。30 / 2.5 / 3.5 的 <a href="cases/30-2.5-3.5-di10/results/review/review.html">10 点组</a> 以 7 赢 3 亏取得最高胜率。<a href="#nearby">对比 14、15、16 点 ↘</a></p>
<section id="all">{table(extra)}</section>
<h2 id="nearby">补测 · 30 / 2.5 / 3.5 的相邻 DI 上限</h2>
<p class="note">4 月 18 日最大的盈利单反向 DI 领先 14.83 点。上限收紧到 14 点会错过这笔 191.44 USDT 的利润，放宽到 16 点则比 15 点多赚 10.47 USDT，但最大回撤增加 1.09 个百分点。两次补测独立列示。</p>
{table([nearby[0], main[2], nearby[1]])}
<footer><nav><a href="../wti-top3-dmi/index.html">查看 WTI 原油对照 ↗</a><a href="trades-all.csv" download>15 组逐笔账单 ↓</a><a href="../gold-top3-dmi/index.html">查看黄金对照 ↗</a><a href="../silver-top3-dmi/index.html">查看白银对照 ↗</a></nav><br>「最大单亏」为扣费后最大的单笔亏损金额，单位 USDT。各组本金 10,000 USDT，每笔保证金 400 USDT，杠杆 10 倍，单边手续费 0.05%。盈亏比 1∶1。期末净额包含持仓浮盈亏和已付费用，胜率只统计平仓单，最大回撤按小时收盘权益计算。<br>每个阈值都从第一根正式 K 线开始独立回放。交易表中 DI 差为按交易方向计算的领先点数，ADX14 仅展示。未计资金费、额外滑点和强平。该区间也用于选参，结果未经样本外验证。</footer>
</main>
<script>
const body=document.querySelector('#all tbody'),items=Array.from(body.rows);
const scores={[[r["net"], r["rate"], r["dd"]] for r in extra]};
document.getElementById('sort').onchange=function(){{
const key=this.selectedIndex,sign=key===2?1:-1;
const indices=items.map((_,i)=>i).sort((a,b)=>sign*(scores[a][key]-scores[b][key]));
indices.forEach(i=>body.appendChild(items[i]));
}};
</script></body></html>"""


class Links(HTMLParser):
    def handle_starttag(self, tag, attrs):
        if tag == "a":
            dest = dict(attrs)["href"].split("#")[0]
            if dest:
                assert (ROOT / dest).is_file(), dest
            else:
                assert 'id="' + dict(attrs)["href"][1:] + '"' in html


Links().feed(html)
(ROOT / "index.html").write_text(html)
