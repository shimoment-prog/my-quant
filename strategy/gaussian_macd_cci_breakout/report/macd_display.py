"""Add display-only standard MACD to the original ETH 15m report."""

import csv
from datetime import datetime
import json
from pathlib import Path


def calculate(inputs: Path, result: dict):
    cfg = json.loads((inputs.parent / "request.json").read_text())
    meta = result["meta"]
    assert cfg["interval"] == meta["interval"] == "15m"
    assert (cfg["macd_fast"], cfg["macd_slow"]) == (12, 26)
    start, end = meta["start_time"], meta["end_time"]
    expected = int(datetime.fromisoformat(cfg["warmup_start"]).timestamp())
    fast = slow = None
    signal = 0.0
    points = {}
    # Carry EMA state over the warm-up boundary, including for first-bar colors/crosses.
    with (inputs.parent / "data/candles-15m.csv").open(newline="") as f:
        for row in csv.DictReader(f):
            time = int(row["open_time"]) // 1000
            if time >= end:
                break
            if time != expected:
                raise ValueError(f"MACD input timestamp mismatch at {time}")
            expected += 900
            close = float(row["close"])
            if fast is None:
                fast = slow = close
            fast += (2 / 13) * (close - fast)
            slow += (2 / 27) * (close - slow)
            dif = fast - slow
            signal += (2 / 10) * (dif - signal)
            if time >= start - 900:
                points[time] = (dif, signal, dif - signal)
    if expected != end or len(points) != len(result["candles"]) + 1:
        raise ValueError("Incomplete MACD series")
    old = next(ind for ind in result["indicators"] if ind["id"] == "dif")
    for item in old["values"]:
        if abs(item["value"] - points[item["time"]][0]) > 1e-8:
            raise ValueError("MACD DIF differs from the recorded strategy indicator")
    return points


def enrich_trades(result, points):
    trades = []
    for t in result["trades"]:
        time = t["key_time"]
        dif, dea, hist = points[time]
        _, prev_dea, prev_hist = points[time - 900]
        if abs(t["key_dif"] - dif) > 1e-8:
            raise ValueError("Signal DIF mismatch")
        cross = (
            "金叉"
            if prev_hist <= 0 < hist
            else "死叉"
            if prev_hist >= 0 > hist
            else "—"
        )
        trades.append(
            dict(
                t,
                key_dea=dea,
                key_hist=hist,
                previous_dea=prev_dea,
                previous_hist=prev_hist,
                macd_cross=cross,
            )
        )
    return dict(result, trades=trades)


def augment_chart(data, points):
    times = range(data["firstTime"], data["meta"]["end_time"], 900)
    dif = next(ind for ind in data["indicators"] if ind["id"] == "dif")
    dif["group"] = "策略 MACD 4C · DIF 四色柱（12 / 26）"
    dif["name"] = "策略 4C"
    dif["color"] = "#23b990"
    dif["prior"] = points[times.start - 900][0]
    idx = data["indicators"].index(dif)
    # Draw bars first so the two overlaid lines stay visible at intersections.
    data["indicators"][idx:idx] = [
        dict(
            id=key,
            name=name,
            pane="oscillator",
            group="MACD · 12 / 26 / 9",
            histogram=col == 2,
            color=color,
            levels=[0] if col == 2 else [],
            prior=points[times.start - 900][col],
            values=[round(points[t][col], 9) for t in times],
        )
        for col, key, name, color in (
            (2, "macd_hist", "柱值", "#26a69a"),
            (0, "macd_dif", "DIF", "#4386f5"),
            (1, "macd_dea", "DEA", "#ef962d"),
        )
    ]


def enhance_template(html, replace):
    html = replace(
        html,
        "heading.textContent = name;",
        """heading.textContent = name;
          if(ind.id==='macd_hist'){
            heading.className='text-small viz-row tabular-nums';
            heading.innerHTML='<b>MACD · 12 / 26 / 9</b><span id="macd-live"></span>'+
              '<label class="form-check"><input type="checkbox" id="macd-crosses">显示金叉 / 死叉</label>';
            const hint=document.createElement('div');
            hint.className='text-small text-muted';
            hint.textContent='蓝线 DIF = EMA12 − EMA26　橙线 DEA = DIF 的 EMA9　四色柱 = DIF − DEA。绿柱为正，红柱为负，颜色加深表示远离零轴。下方 4C 用 DIF 本身判断进场。';
            box.append(hint);
          }""",
    )
    html = replace(
        html,
        "node.className = 'review-oscillator-chart';",
        """node.className = 'review-oscillator-chart';
          if(ind.id==='macd_hist')node.style.height='205px';""",
    )
    html = replace(
        html,
        "if (!histogram) return {time,value};",
        """if (!histogram) return {time,value};
        if(ind.id==='macd_hist'){
          const prior=values.get(prevTime)??ind.prior;
          return {time,value,color:value>=0?(value>prior?'#26a69a':'#91d4c8'):(value<prior?'#ef5350':'#f5a7ad')};
        }""",
    )
    html = replace(
        html,
        "    const result=t=>",
        """    const macdDif=indicatorSeries.find(s=>s.ind.id==='macd_dif').series;
    const histInd=indicators.find(i=>i.id==='macd_hist'),histValues=valueMaps.get('macd_hist');
    const crosses=new Map();
    bars.forEach(({time},i)=>{
      const last=i?histValues.get(bars[i-1].time):histInd.prior,now=histValues.get(time);
      if(last<=0&&now>0)crosses.set(time,'金叉');
      if(last>=0&&now<0)crosses.set(time,'死叉');
    });
    q('macd-crosses').addEventListener('change',e=>{
      macdDif.setMarkers(e.target.checked?[...crosses].map(([time,text])=>({
        time,text,position:text==='金叉'?'belowBar':'aboveBar',shape:'circle',size:.6,
        color:text==='金叉'?'#20ae8a':'#ef5350'
      })):[]);
    });
    const result=t=>""",
    )
    html = replace(
        html,
        "const readings=indicators.map(ind=>",
        """const h=histValues.get(time);
      const state=crosses.get(time)??(h>0?'DIF 在 DEA 上方':h<0?'DIF 在 DEA 下方':'两线重合');
      q('macd-live').textContent=[fmtDate(time),'DIF '+fmt(valueMaps.get('macd_dif').get(time),4),
        'DEA '+fmt(valueMaps.get('macd_dea').get(time),4),'柱值 '+fmt(h,4),state].join('　');
      const readings=indicators.filter(ind=>ind.id!=='dif').map(ind=>""",
    )
    html = replace(
        html,
        "priceNode.addEventListener('pointerleave',resetReadout);",
        "panes.forEach(({node})=>node.addEventListener('pointerleave',resetReadout));",
    )
    html = replace(
        html,
        "q('eth-selected-prices').innerHTML=[",
        """q('eth-selected-prices').innerHTML=[
        '关键 K · DIF '+fmt(t.key_dif,4),'DEA '+fmt(t.key_dea,4),'柱值 '+fmt(t.key_hist,4),
        '交叉 '+t.macd_cross,""",
    )
    html = replace(
        html,
        '<th id="eth-time-header">',
        '<th>关键 K · DIF</th><th>DEA</th><th>柱值</th><th>交叉</th><th id="eth-time-header">',
    )
    html = replace(
        html,
        "<td>${esc(fmtDate(t.entry_time))}</td>",
        "<td>${fmt(t.key_dif,4)}</td><td>${fmt(t.key_dea,4)}</td><td>${fmt(t.key_hist,4)}</td>"
        "<td>${t.macd_cross}</td><td>${esc(fmtDate(t.entry_time))}</td>",
    )
    html = replace(html, 'colspan="13"', 'colspan="17"')
    html = replace(html, 'colspan="8">全区间', 'colspan="12">全区间')
    html = replace(
        html,
        "'前一根DIF','CCI'",
        "'前一根DIF','DEA','前一根DEA','MACD柱','前一根MACD柱','交叉','CCI'",
    )
    html = replace(
        html,
        "t.previous_dif,t.key_cci",
        "t.previous_dif,t.key_dea,t.previous_dea,t.key_hist,t.previous_hist,t.macd_cross,t.key_cci",
    )
    return html
