"""Presentation for the first-entry-only CCI exits with DIF or a fixed target."""

import base64


def exit_columns(rows, trades, fixed_rr=None):
    fields = ["平仓参考价", "离场 CCI", "DIF 绝对值 t-2", "DIF 绝对值 t-1", "DIF 绝对值 t"]
    index = rows[0].index("止盈点")
    extreme = rows[0].index("前置极值CCI")
    if fixed_rr is not None:
        fields = ["止盈点", "目标 R", "平仓参考价", "离场 CCI"]
    rows[0][index : index + 1] = fields
    rows[0][rows[0].index("其他成本")] = "净付资金费"
    for row, t in zip(rows[1:], trades):
        values = [t.get("exit_reference"), t.get("exit_cci"), *t.get("exit_abs_dif", [None] * 3)]
        if fixed_rr is not None:
            values = [t["target"], fixed_rr, t.get("exit_reference"), t.get("exit_cci")]
        row[index : index + 1] = [round(v, 9) if v is not None else "" for v in values]
    for row in rows:
        del row[extreme]


def analysis(renderer, output, result, comparison):
    trades, meta = result["trades"], result["meta"]
    new = meta["simulation"]
    limit = meta["exit_cci_limit"]
    rr = meta.get("reward_risk")
    equity = renderer.write_monthly_equity(output, result)
    streaks = renderer.streak_text(trades, "USDT")
    scope = f"{meta['symbol']} · 15 分钟 · 北京时间"
    start, end = [renderer.local_text(meta[key], meta["timezone"])[:10] for key in ("start_time", "end_time")]

    def comparison_row(s):
        return (
            f"| {s['name']} | {s['trades']} | {s['win_rate_pct']:.2f}% | {s['net_pnl']:+,.2f} | "
            f"{s['final_equity']:,.2f} | {s['max_drawdown_pct']:.2f}% | {s['win_streak']} / {s['loss_streak']} |"
        )

    def row(label, s):
        return (
            f"| {label} | {s['trades']} | {s['wins']} / {s['losses']} | {s['win_rate_pct']:.2f}% | "
            f"{s['gross_pnl']:+,.2f} | {s['fees']:,.2f} | {s['funding_paid_net']:+,.2f} | {s['net_pnl']:+,.2f} |"
        )

    if rr is not None:
        cci = new["by_exit"]["CCI"]
        title = f"首单 · CCI ±{limit} 与 {rr:g}R"
        lead = f"固定目标为 **{rr:g}R**，净盈亏为 **{new['net_pnl']:+,.2f} USDT**。期末权益 {new['final_equity']:,.2f} USDT。"
        reason = (
            f"CCI 提前平仓 {cci['trades']} 笔，其中 {cci['wins']} 笔盈利，合计 {cci['net_pnl']:+,.2f} USDT。"
        )
        heading = "三组固定止盈目标对比"
        group = row(f"触及 {rr:g}R 止盈", new["by_exit"]["止盈"])
        note = "CCI 组只统计在触及止盈或止损前，收盘满足阈值的交易。它的胜率不能代表全部入场信号。"
        controls = "每组均保留 CCI 提前平仓，唯一变动的是止盈距离。"
        exits = f"""1. 以关键 K 收盘价到固定中轨止损的距离为 1R。多单向上、空单向下设置 {rr:g}R 止盈。
2. 从下一根 K 棒起，触及止盈或止损立即平仓。只有平仓后才重新判断下一段趋势的首单。
3. 若收盘仍持仓，多单 CCI 严格大于 {limit}、空单严格小于 −{limit} 时按收盘价提前平仓，否则继续持仓。

本组有 {len(new["dual_touch_bars"])} 根 K 棒同时触及两个价位。用 1 分钟数据复核后，仍无法确定先后的有 {len(new["unresolved"])} 根。MACD 4C 只参与开仓判断。"""
        fills = "固定止盈按限价成交。入场、止损、CCI 平仓各计 2 个基点不利滑点，价格取整至 0.01"
    else:
        old = comparison[1]
        dif = new["by_exit"]["DIF"]
        gross_losses = sum(t["gross_pnl"] < 0 for t in trades if t.get("exit_kind") == "DIF")
        title = "高斯通道首单复盘"
        lead = f"首单改用 CCI 和 DIF 平仓后，净盈亏为 **{new['net_pnl']:+,.2f} USDT**。较固定 1R 变化 **{new['net_pnl'] - old['net_pnl']:+,.2f} USDT**。"
        reason = f"DIF 由强转弱触发 {dif['trades']} 笔，合计 {dif['net_pnl']:+,.2f} USDT。"
        heading = "两种首单退出方式的差异"
        group = row("DIF 由增转减", dif)
        note = f"DIF 离场的 {dif['losses']} 笔净亏损中，{gross_losses} 笔在扣费前已经亏损。CCI 组只包含在止损和 DIF 离场前达到阈值的交易，不能用这组胜率预测入场表现。"
        controls = "原首单的 1R 止盈按限价成交。"
        exits = f"""1. 从关键 K 的下一根起，盘中先检查固定中轨止损。若开盘跳过止损价，以开盘价为成交参考。
2. 未止损时，看收盘 CCI。多单严格超过 {limit}，空单严格低于 −{limit}，立即平仓。
3. 否则比较连续三根 DIF 柱的绝对值。中间一根严格高于前后两根时，在第三根收盘平仓。

DIF 等于收盘价 EMA12 减 EMA26。标准 MACD 的 DIF、DEA 和差值柱仅供看图。未设固定止盈价，浮亏时也按信号退出。"""
        fills = "进场和指标离场按收盘价估算。进出各计 2 个基点不利滑点，价格向不利方向取整到 0.01"
    table = "\n".join(comparison_row(item) for item in comparison)
    return f"""# ETHUSDT · {title} {{#backtest-result}}

{lead}

- {new["trades"]} 笔平仓中 {new["wins"]} 笔盈利、{new["losses"]} 笔亏损。净胜率 {new["win_rate_pct"]:.2f}%，期末持仓 {new["open_trades"]} 笔。
- {reason}
{streaks}

@answer scope="{scope}"
@meta locale=zh-CN style=clean

## {heading} {{#comparison span=12}}

| 首单方案 | 平仓笔数 | 胜率 | 净盈亏 | 期末权益 | 最大回撤 | 最长连赢 / 连亏 |
| --- | --- | --- | --- | --- | --- | --- |
{table}

每组各用 10,000 USDT 独立回放，同一时刻只持一笔。退出时刻影响下一次入场机会，因此笔数会变化。{controls}

## 哪些交易带来盈亏？ {{#exit-groups span=12}}

| 分组 | 笔数 | 赢 / 亏 | 净胜率 | 毛盈亏 | 手续费 | 净付资金费 | 净盈亏 |
| --- | --- | --- | --- | --- | --- | --- | --- |
{row("CCI 提前平仓", new["by_exit"]["CCI"])}
{group}
{row("触及中轨止损", new["by_exit"]["止损"])}
{row("合计", new)}
{row("其中多单", new["by_side"]["long"])}
{row("其中空单", new["by_side"]["short"])}

金额单位为 USDT。毛盈亏已计入滑点，负资金费表示净收取。逐笔净盈亏等于毛盈亏减去手续费和净付资金费。

{note}

## 账户资金变化 {{#account-equity span=12}}

{equity}

## 什么时候开第一笔？ {{#entries}}

| 指标 | 做多 | 做空 |
| --- | --- | --- |
| 高斯通道 | 中轨上升 | 中轨下降 |
| 关键 K | 阳线收在上轨之上 | 阴线收在下轨之下 |
| MACD 4C | DIF 为正且增加 | DIF 为负且减小 |
| CCI 20 | 大于 0 且不超过 200，较前一根升高 | 不低于 −200 且小于 0，较前一根降低 |

每段同色趋势只做一次首单，关掉加码。高斯通道采用两极、144 周期、1.414 倍。高斯价格和 CCI 使用最高价、最低价、收盘价的均值。

## 如何按顺序平仓？ {{#exits}}

{exits}

## 成交和风险口径 {{#scope span=12}}

| 项目 | 口径 |
| --- | --- |
| 行情 | 币安 ETHUSDT U 本位永续，{start} 00:00 至 {end} 00:00 前，{len(result["candles"]):,} 根 15 分钟 K 线 |
| 仓位 | 保证金 400 USDT，10 倍杠杆，数量按 0.001 ETH 向下取整 |
| 成交 | {fills} |
| 费用 | 单边手续费 0.05%。用历史资金费率和结算标记价，先结算已有持仓，再处理同一时刻的收盘委托 |
| 回撤 | 每根收盘按标记价计算权益，取相对历史最高权益的最大跌幅 |
| 图表 | 资金图按 UTC 汇总。逐笔明细用北京时间。盘中止损仅显示可确定的时间区间 |

未模拟订单簿、网络延迟或强平。历史表现不能保证未来收益。
"""


def rr_shell(template, meta, replace):
    cards = []
    for row in meta["comparison"]:
        ratio = row["reward_risk"]
        current = ' aria-current="page"' if ratio == meta["reward_risk"] else ""
        cards.append(
            f'<a href="../../{ratio:g}r/review/review.html"{current}><b>{ratio:g}R</b>'
            f"<span>{row['trades']} 笔 · 胜率 {row['win_rate_pct']:.2f}%</span>"
            f"<strong>{row['net_pnl']:+,.2f} USDT</strong></a>"
        )
    css = """
    .rr-nav {display:flex;flex-wrap:wrap;gap:10px;margin-bottom:14px}
    .rr-nav a {display:flex;flex:1 1 230px;flex-wrap:wrap;align-items:center;gap:6px 12px;padding:12px 14px;
       text-decoration:none;border:1px solid var(--shell-rule);border-radius:9px;
       color:var(--shell-ink);font-variant-numeric:tabular-nums;background:var(--shell-panel)}
    .rr-nav a[aria-current],.rr-nav a:hover {border-color:var(--shell-accent)}
    .rr-nav a[aria-current] b {color:var(--shell-accent)}
    .rr-nav span {font-size:13px;color:var(--shell-muted)}
    .rr-nav strong {margin-left:auto;font-weight:500}
    """
    template = replace(template, "</style>\n</head>", css + "</style>\n</head>")
    return replace(
        template,
        "</header>",
        '</header><nav class="rr-nav" aria-label="切换止盈倍数">' + "".join(cards) + "</nav>",
    )


def enhance(html, replace, ledger, fixed_rr=None):
    # Reuse the audited on-disk CSV, so both download paths have identical columns.
    start = html.index("    q('eth-export-ledger').addEventListener")
    end = html.index("    function theme()", start)
    encoded = base64.b64encode(ledger.read_bytes()).decode("ascii")
    html = (
        html[:start]
        + """    q('eth-export-ledger').addEventListener('click',()=>{
      const link=document.createElement('a');
      link.download='ETHUSDT-15m-first-only.csv';
      link.href='data:text/csv;charset=utf-8;base64,"""
        + encoded
        + """';
      link.click();
    });
"""
        + html[end:]
    )
    html = replace(
        html,
        '<label class="form-label" for="eth-trade-select">',
        """<label class="form-label" for="exit-filter">离场原因
      <select id="exit-filter" aria-label="离场原因">
        <option value="all">全部</option><option value="CCI">CCI 提前平仓</option>
        <option value="DIF">DIF 由增转减</option><option value="止损">中轨止损</option>
      </select>
    </label>
    <label class="form-label" for="eth-trade-select">""",
    )
    html = replace(
        html,
        "const filter=q('eth-result-filter');",
        """const filter=q('eth-result-filter'),exitFilter=q('exit-filter');
    for(const option of exitFilter.options){
      const count=records.filter(({t})=>option.value==='all'||option.value===t.exit_kind).length;
      option.textContent+='（'+count+'）';
    }
    exitFilter.addEventListener('change', applyTradeFilter);""",
    )
    html = replace(
        html,
        "visibleTrades=filter.value==='all'?records:records.filter(({t})=>result(t)===filter.value);",
        """visibleTrades=records.filter(({t})=>
        (filter.value==='all'||result(t)===filter.value) &&
        (exitFilter.value==='all'||t.exit_kind===exitFilter.value));""",
    )
    if fixed_rr is None:
        html = replace(html, "下方 4C 用 DIF 本身判断进场。", "下方 4C 用 DIF 本身判断进场和离场。")
    else:
        html = replace(
            html,
            '<option value="DIF">DIF 由增转减</option>',
            f'<option value="止盈">固定 {fixed_rr:g}R 止盈</option>',
        )
        html = replace(html, "ETHUSDT-15m-first-only.csv", f"ETHUSDT-15m-CCI-{fixed_rr:g}R.csv")
    html = replace(
        html,
        "heading.textContent = name;",
        """heading.textContent = name;
          if(ind.id==='dif') heading.textContent+=meta.reward_risk?'　仅判断开仓':'　连续三根绝对值先增后减，在第三根收盘离场';
          if(ind.id==='cci'){
            heading.textContent+='　入场边界 ±200　提前平仓阈值 ±'+meta.exit_cci_limit;
            heading.title='盘中保护单优先，CCI 仅在收盘时检查';
          }""",
    )
    html = replace(
        html,
        "if(ind.id==='macd_hist')node.style.height='205px';",
        """if(ind.id==='macd_hist'||ind.id==='cci')node.style.height='205px';""",
    )
    html = replace(
        html,
        "price:level, color:colors.muted, lineStyle:",
        """price:level, color:Math.abs(level)===meta.exit_cci_limit?colors.orange:colors.muted, lineStyle:""",
    )
    html = replace(
        html,
        "levels.forEach(line=>line.applyOptions({color:colors.muted}))",
        "levels.forEach((line,i)=>line.applyOptions({color:Math.abs(ind.levels[i])===meta.exit_cci_limit?colors.orange:colors.muted}))",
    )
    html = replace(
        html, "const end=valid(t.exit_time)?t.exit_time:t.exit_bar_start;", "const end=t.exit_bar_start;"
    )
    html = replace(html, "text:`#${t.id}平`", "text:`#${t.id} ${t.exit_kind}平`")
    html = replace(html, "t.key_time===time||markerTime(t.entry_time)===time||", "t.key_time===time||")
    html = replace(
        html,
        "(valid(t.exit_time??t.exit_bar_start)&&markerTime(t.exit_time??t.exit_bar_start)===time)",
        "valid(t.exit_bar_start)&&markerTime(t.exit_bar_start)===time",
    )
    html = replace(
        html,
        "● 平仓　蓝框：策略提供的信号 K（若有）",
        "● 平仓触发 K　蓝框标出开仓信号 K。横轴为 K 棒开盘时间，收盘信号在 15 分钟后成交。",
    )
    if fixed_rr is not None:
        return fixed_target_chart(html, replace)
    html = replace(
        html,
        "仓位框显示入场时的止盈止损；缺失价格不补造。若提供移动水平，虚线显示其变化。退出区间末端用于画框时，不代表精确成交时刻。",
        "浅红区为开仓至固定止损的风险范围，深红或绿色显示实际亏损或盈利价差，均未扣费。盘中止损以区间末端画框。",
    )
    html = replace(html, "t.entry_price,t.stop,t.target,...", "t.entry_price,t.stop,t.exit_price,...")
    html = replace(
        html,
        "yTarget=valid(t.target)?candleSeries.priceToCoordinate(t.target):null",
        "yExit=valid(t.exit_price)?candleSeries.priceToCoordinate(t.exit_price):null",
    )
    start = html.index("        if(yEntry!=null&&yStop!=null&&yTarget!=null)")
    end = html.index(".forEach(([level,color,label])", start)
    html = (
        html[:start]
        + """        const exitColor=t.gross_pnl>=0?colors.green:colors.red;
        if(yEntry!=null&&yStop!=null)svg('rect',{x:a,y:Math.min(yEntry,yStop),width:w,
          height:Math.max(1,Math.abs(yEntry-yStop)),fill:colors.red,opacity:opacity*.6},g);
        if(yEntry!=null&&yExit!=null)svg('rect',{x:a,y:Math.min(yEntry,yExit),width:w,
          height:Math.max(1,Math.abs(yEntry-yExit)),fill:exitColor,opacity:opacity*1.4},g);
        [[t.entry_price,colors.blue,'入场'],[t.stop,colors.red,'止损'],[t.exit_price,exitColor,'平仓']]"""
        + html[end:]
    )
    html = replace(
        html, "Math.min(start+5,plotRight-130)", "Math.min(label==='平仓'?finish+7:start-100,plotRight-115)"
    )
    html = replace(html, "`止盈 ${price(t.target)}`", "`离场 ${t.exit_reason||'持仓中'}`")
    html = replace(
        html,
        "入场 ${fmtDate(t.entry_time)} [· ${result(t)}]`;",
        """入场 ${fmtDate(t.entry_time)} [· ${result(t)}] · ${t.exit_reason||'持仓中'}`;
      if(t.exit_abs_dif) q('eth-key-summary').textContent+='　CCI '+fmt(t.exit_cci,2)+
        '　DIF 绝对值 '+t.exit_abs_dif.map(v=>fmt(v,4)).join(' → ');""",
    )
    html = replace(html, "<th>止盈点</th>", "<th>离场 CCI</th><th>DIF 绝对值 · 最近三根</th>")
    html = replace(
        html,
        "<td>${price(t.target)}</td>",
        """<td>${fmt(t.exit_cci,2)}</td><td>${t.exit_abs_dif?.map(v=>fmt(v,4)).join(' → ')||'—'}</td>""",
    )
    html = replace(html, 'colspan="17"', 'colspan="18"')
    html = replace(html, 'colspan="12">全区间', 'colspan="13">全区间')
    html = html.replace("其他成本", "净付资金费")
    return html


def fixed_target_chart(html, replace):
    html = replace(
        html,
        "仓位框显示入场时的止盈止损；缺失价格不补造。若提供移动水平，虚线显示其变化。退出区间末端用于画框时，不代表精确成交时刻。",
        "仓位框标出计划止盈和固定止损，圆点表示实际平仓价。盘中触价无需等收盘，离场 CCI 留空。",
    )
    html = replace(
        html,
        "入场 ${fmtDate(t.entry_time)} [· ${result(t)}]`;",
        """入场 ${fmtDate(t.entry_time)} [· ${result(t)}] · ${t.exit_reason||'持仓中'}`;
      if(valid(t.exit_cci)) q('eth-key-summary').textContent+='　收盘 CCI '+fmt(t.exit_cci,2);
      if(valid(t.exit_price)) q('eth-key-summary').textContent+='　平仓价 '+price(t.exit_price);""",
    )
    html = replace(html, "<th>止盈点</th>", "<th>止盈点</th><th>离场 CCI</th>")
    html = replace(
        html, "<td>${price(t.target)}</td>", "<td>${price(t.target)}</td><td>${fmt(t.exit_cci,2)}</td>"
    )
    html = replace(html, 'colspan="17"', 'colspan="18"')
    html = replace(html, 'colspan="12">全区间', 'colspan="13">全区间')
    return html.replace("其他成本", "净付资金费")
