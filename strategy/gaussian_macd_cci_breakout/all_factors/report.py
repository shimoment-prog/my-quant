"""Offline parameter comparison with compact per-column data and selected equity paths."""

from __future__ import annotations

import argparse
import array
import base64
import csv
import json
import math
import sys
from pathlib import Path

# Freeze input parameters and headline numbers precisely. Secondary money
# columns keep four decimals for the browser. CSV exports retain full precision.
LAYOUT = [
    ("B", 1, "tf period poles fast slow cci limit di adx years mw ml open"),
    ("H", 1, "trades wins adds dual unresolved train_trades test_trades base_id"),
    ("H", 1000, "mult rr stop"),
    ("I", 1, "id"),
    ("d", 1, "net wr dd"),
    ("i", 1000000, "pf test_wr train_wr"),
    (
        "i",
        10000,
        "add_net fees funding settled stress_net base_net y1 y2 y3 y4 y5 train_net test_net",
    ),
]
TFS = {"15m": 15, "30m": 30, "1h": 60}
BASELINE = Path(__file__).resolve().parent.parent / "no_dmi/results/grid.csv"


def read_grid(path):
    fields = {
        key: (array.array(typecode), scale)
        for typecode, scale, keys in LAYOUT
        for key in keys.split()
    }
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream)
        header = next(reader)
        tf = header.index("tf")
        batches = [
            (header.index(key), col.append, factor)
            for key, (col, factor) in fields.items()
            if col.typecode != "d"
        ]
        decimals = [
            (header.index(key), col.append)
            for key, (col, _) in fields.items()
            if col.typecode == "d"
        ]
        for row in reader:
            row[tf] = TFS[row[tf]]
            for pos, append, factor in batches:
                append(round(float(row[pos]) * factor))
            for pos, append in decimals:
                append(float(row[pos]))
    ids = fields["id"][0]
    if not ids or len(set(ids)) != len(ids):
        raise ValueError("参数编号重复或不存在")
    if BASELINE.is_file():
        baseline = {
            k: array.array("d", [float("nan")]) * (max(fields["base_id"][0]) + 1)
            for k in ("net", "wr", "dd", "trades")
        }
        with BASELINE.open(encoding="utf-8-sig", newline="") as stream:
            for r in csv.DictReader(stream):
                idx = int(r["id"])
                if idx < len(baseline["net"]):
                    for k, col in baseline.items():
                        col[idx] = float(r[k])
        if not all(math.isfinite(baseline["net"][x]) for x in fields["base_id"][0]):
            raise ValueError("未找到对应的上轮组号")
        fields.update({"old_" + k: (col, 1) for k, col in baseline.items()})
    return fields


def write_report(results: Path, output: Path):
    fields = read_grid(results / "grid.csv")
    focus = json.loads((results / "focus.json").read_text(encoding="utf-8"))
    ids = fields["id"][0]
    for f in focus:
        index = ids.index(int(f["id"]))
        f["id"] = str(f["id"])
        f["row"] = index
        if (
            len(f["daily"]) != 1827
            or abs(f["daily"][-1] - 10000 - fields["net"][0][index]) > 1e-5
        ):
            raise ValueError(f"组合 {f['id']} 的每日权益记录缺失或有差异")
    start, end = PAGE.split("__COLUMNS__")
    focus_json = json.dumps(
        focus, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    types = {
        "B": "Uint8Array",
        "H": "Uint16Array",
        "i": "Int32Array",
        "I": "Uint32Array",
        "d": "Float64Array",
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8") as out:
        out.write(start.replace("__FOCUS__", focus_json.replace("<", "\\u003c")))
        for name, (data, scale) in fields.items():
            if sys.byteorder != "little":
                data.byteswap()
            encoded = base64.b64encode(data).decode("ascii")
            out.write(f"unpack('{name}',{types[data.typecode]},{scale},'{encoded}');\n")
        out.write(end)
    print(
        f"Wrote {output} ({len(ids):,} rows, {len(focus)} curves, {output.stat().st_size / 1e6:.1f} MB)"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--results", type=Path, default=Path(__file__).with_name("results")
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    write_report(args.results, args.output or args.results / "index.html")


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ETHUSDT · 高斯突破加码 · CCI、DMI 和 ADX 五年回测</title>
<style>
:root{color-scheme:light dark;--bg:#f3f6fa;--paper:#fff;--ink:#13263b;--muted:#52667d;--line:#dbe4ee;--blue:#225fbe;--up:#007659;--dn:#b33a49;--tint:#edf4ff}
@media(prefers-color-scheme:dark){:root{--bg:#0d1825;--paper:#14253a;--ink:#eef5ff;--muted:#b5c7da;--line:#30445c;--blue:#86b8ff;--up:#62e2ba;--dn:#ff9a9f;--tint:#203653}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.55 system-ui,"PingFang SC",sans-serif;font-variant-numeric:tabular-nums}
main{width:min(1460px,95%);margin:auto;padding:24px 0 50px}
header,.row,nav{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
h1,h2,h3,p{margin:0}h1{font-size:clamp(22px,2.2vw,29px);letter-spacing:-.6px}h2{font-size:18px}h3{font-size:15px}
p,small,label{color:var(--muted);font-size:13px}a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}
nav a,button,select,input{border:1px solid var(--line);border-radius:7px;padding:6px 10px;background:var(--paper);font:inherit;color:var(--ink);max-width:100%}
button,select{cursor:pointer}button:hover,select:hover{border-color:var(--blue)}button:disabled{opacity:.4;cursor:default}
nav a:first-child,button[aria-pressed=true]{background:#205aaa;border-color:#205aaa;color:#fff}
section,details{background:var(--paper);border:1px solid var(--line);border-radius:13px;padding:18px 21px;margin-top:16px}
summary{cursor:pointer;font-weight:600}details p{margin-top:8px}
#tabs{display:flex;gap:7px;flex-wrap:wrap;margin:12px 0}#tabs button{font-size:13px}
#more{max-width:min(420px,70vw)}#params{margin-top:12px;color:var(--ink);font-weight:550}
.metrics{display:grid;grid-template-columns:repeat(6,1fr);gap:12px;padding:12px 0;margin:12px 0;border-block:1px solid var(--line)}
.metrics strong{display:block;font-size:clamp(17px,1.65vw,24px);font-weight:600}
.up{color:var(--up)}.dn{color:var(--dn)}.blue{color:var(--blue)}
.plots{display:grid;grid-template-columns:minmax(0,2.4fr) minmax(310px,1fr);gap:22px}
#graph{position:relative;width:100%;height:248px;touch-action:pan-y}canvas{display:block;width:100%;height:100%;cursor:crosshair}
#tip{position:absolute;top:10px;pointer-events:none;background:var(--paper);border:1px solid var(--line);box-shadow:0 3px 12px #101d3420;padding:8px 12px;border-radius:8px;font-size:13px}
#annual{display:grid;gap:17px;margin:20px 0}#annual>div{display:grid;gap:7px;grid-template-columns:60px 1fr 90px;align-items:center;text-align:right;font-size:13px}
.track{height:19px;position:relative;background:linear-gradient(90deg,transparent calc(50% - 1px),var(--muted) calc(50% - 1px),var(--muted) 50%,transparent 50%)}
.track i{position:absolute;top:2px;height:15px;border-radius:2px;background:currentColor}
.filters{display:flex;gap:8px;align-items:end;flex-wrap:wrap;margin:12px 0}.filters label{flex:1 0 110px}.filters input[type=search]{min-width:100px} #paired{padding:8px 10px;border-radius:6px;background:var(--tint);margin-top:10px;font-size:13px}
.filters select,.filters input{display:block;width:100%;margin-top:3px;padding:7px}
.scroll{overflow:auto;max-height:510px;border-block:1px solid var(--line);margin:10px 0}
table{border-spacing:0;width:100%;text-align:right;white-space:nowrap;font-size:13px}
th,td{padding:8px 11px;border-bottom:1px solid var(--line)}
th{position:sticky;top:0;z-index:2;background:var(--paper);color:var(--muted);font-weight:600}
td:first-child,th:first-child{position:sticky;left:0;background:var(--paper);text-align:left;z-index:1}
th:first-child{z-index:3}th button,td button{border:0;padding:0;background:none;color:inherit}
td button{color:var(--blue);font-weight:600}tr:hover td,th[aria-sort]{background:var(--tint);color:var(--blue)}
tr:hover td.up{color:var(--up)}tr:hover td.dn{color:var(--dn)}
#page{width:72px}#count{font-weight:600}
@media(max-width:900px){.plots{grid-template-columns:1fr}.metrics{grid-template-columns:repeat(3,1fr)}}
@media(max-width:600px){main{padding-top:15px}section,details{padding:12px}.metrics{grid-template-columns:repeat(2,1fr)}nav a,button{padding:6px 8px;font-size:13px}.filters label{flex-basis:40%}#graph{height:210px}}
</style></head><body><main>
<header><div><small>币安 ETHUSDT 永续　/　2021.12.22 — 2026.12.22　/　北京时间</small>
<h1>高斯通道顺势突破加码 · 五年回测</h1><p>高斯通道 × MACD 4C × CCI × DMI 14 × ADX 14</p></div>
<nav><a href="report.html">研究结论 ↗</a><a href="trades.html" id="tradePage">逐笔 K 线 ↗</a><a href="grid.csv" download>全部参数 CSV</a><a href="trade-ledger.csv" download>入选交易明细 CSV</a></nav></header>
<section id="picked">
<div class="row"><h2 id="profile">重点组合</h2><small>每组本金 10,000 USDT　·　每单保证金 400 USDT × 10 倍</small></div>
<div id="tabs"></div>
<div class="row"><a id="detail" href="trades.html">打开本组逐笔 K 线 →</a>
<label>更多组合　<select aria-label="重点组合" id="more"></select></label></div><p id="params"></p><div id="paired" hidden></div><div id="metrics" class="metrics"></div>
<div class="plots"><div>
<div class="row"><h3>账户资金变化 <small>· USDT</small></h3>
<select aria-label="权益显示范围" id="range"><option value="0">完整五年</option><option value="1">前四年</option><option value="2">最后一年</option></select></div>
<div id="graph"><canvas id="chart" aria-label="每日账户权益，左右键按日查看" tabindex="0"></canvas><aside id="tip" hidden></aside></div>
<p>每日零点采样，虚线为初始本金。移动光标或使用左右键查看日期和金额。</p></div>
<div><div class="row"><h3>分年净盈亏 <small>· USDT</small></h3><small id="years"></small></div>
<div id="annual"></div><p>每年 12 月 22 日零点按权益分段。绿色向右为盈利，红色向左为亏损，跨年持仓延续。</p></div></div>
</section>
<section>
<div class="row"><h2>全部参数组合</h2><span id="count" aria-live="polite"></span></div>
<div class="filters" id="filters">
<label>K 线周期<select id="tf"></select></label><label>高斯周期<select id="period"></select></label>
<label>极点<select id="poles"></select></label><label>止损下限<select id="stop"></select></label><label>通道倍数<select id="mult"></select></label><label>MACD 快 / 慢<select id="macd"></select></label><label>CCI 周期<select id="cci"></select></label>
<label>CCI 阈值<select id="limit"></select></label><label>顺向 DI 差<select id="di"></select></label><label>ADX<select id="adx"></select></label><label>目标<select id="rr"></select></label>
<label>最低净胜率 %<input type="number" id="win" min="0" max="100" step="0.1" placeholder="不限"></label>
<label>组合编号<input type="search" id="search" inputmode="numeric" placeholder="精确查找"></label>
<label>上轮组号<input type="search" id="old" inputmode="numeric" placeholder="未加 DMI"></label><label>最大回撤上限 %<input type="number" id="drawdown" min="0" step="0.1" placeholder="不限"></label><button id="reset">重置</button></div>
<div class="row"><p>点击表头排序，点击 ★ 编号查看曲线。上轮组号对应未启用 DMI 和 ADX 时的同一套参数。</p>
<label><input type="checkbox" id="every"> 五个年度均盈利</label><label><input type="checkbox" id="positive"> 仅显示累计盈利</label></div>
<div class="scroll" id="scroll"><table><thead id="head"></thead><tbody id="body"></tbody></table></div>
<div class="row"><p>单位为 USDT。前四年和最后一年分别空仓起算，分段结果不能直接相加。</p>
<nav><button id="prev">上一页</button><label>第 <input id="page" type="number" min="1" value="1"> 页 <span id="total"></span></label><button id="next">下一页</button></nav></div>
</section>
<details open><summary>规则、对照组和数据说明</summary>
<p>多单要求高斯中轨上升、阳线收在上轨外，DIF 为正且增强。空单反向。CCI 采用 HLC3。多单 CCI 为正、比前一根高且不超过上限，空单为负、比前一根低且不低于下限。</p><p>首单和加码都要求顺向 DI 差达到设定下限，ADX 严格大于设定下限。多单顺向差为 +DI 减 −DI，空单反过来。两者均采用 Wilder 14 周期。</p>
<p>首单止损取中轨。平仓后若趋势延续，多单须先出现 CCI 严格超过上限，空单须先跌破下限。此后重新满足全部条件才加码。加码止损取同侧外轨，加码止损后结束本轮，每轮最多加码三次，同一时间只持一单。参考止损距离须低于 8%。</p>
<p>单边手续费 0.05%，进场和止损各计 2 个基点不利滑点，含历史资金费。未模拟盘口深度、实际延迟与强平。胜率只计算已平仓净盈利笔数占比，净盈亏含期末持仓。压力测试在原成交金额上每边多扣 0.03%，保持成交不变。</p>
<p>完整五年的排名包含最后一年的数据。另按前四年净利和胜率分别取前 50 组，最后一年从空仓开始复核。</p>
<p>15 分钟行情中有 6 根与分钟合成价格存在差异。信号沿用原始 15 分钟数据。同根双触发按 1 分钟先后判定，仍有歧义则按止损优先。5,478 次资金结算中，2,036 个早期结算价用同期标记价开盘值估算。</p>
<p><a href="last-round.csv" download>上轮五组各加九种过滤条件</a>　·　<a href="robustness.csv" download>三组参数附近补测与单独开关 DI 或 ADX</a>　·　<a href="sensitivity.csv" download>单项参数变化</a>　·　<a href="no-cci.csv" download>无 CCI 版本两组加入 CCI</a></p>
<p><a href="selected.csv" download>重点组合</a>　·　<a href="previous.csv" download>原五组参数核对</a>　·　<a href="paired.csv" download>DI 与 ADX 组合对比</a>　·　<a href="train_net-top50.csv" download>前四年净利前 50 组</a>　·　<a href="train_wr-top50.csv" download>前四年胜率前 50 组</a></p>
</details></main>
<script>
const focus=__FOCUS__, $=id=>document.getElementById(id);
const columns={},scales={},selected=new Map(focus.map(f=>[f.id,f]));
// Decode one column at a time. Only the visible table rows become JS objects.
function unpack(k,Type,scale,data){
 const raw=atob(data),bytes=new Uint8Array(raw.length);
 for(let j=0;j<bytes.length;j++)bytes[j]=raw.charCodeAt(j);
 columns[k]=new Type(bytes.buffer);scales[k]=scale;
}
__COLUMNS__
const nRows=columns.id.length,withOld=!!columns.old_net;
columns.macd=new Uint16Array(nRows);
scales.macd=1;
for(let i=0;i<nRows;i++)columns.macd[i]=columns.fast[i]*100+columns.slow[i];
if(withOld)for(const k of ['net','wr','dd']){
 const delta=columns['delta_'+k]=new Float64Array(nRows);
 scales['delta_'+k]=1;
 for(let i=0;i<nRows;i++)delta[i]=columns[k][i]-columns['old_'+k][columns.base_id[i]];
}
const fields=Object.keys(columns).filter(k=>!k.startsWith('old_'));
function at(i){
 const r={};
 for(const k of fields)r[k]=columns[k][i]/scales[k];
 return r;
}
const currency=new Intl.NumberFormat('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
const fmt=v=>v==null?'—':currency.format(v), pct=v=>v==null?'—':fmt(v)+'%', tone=v=>v>0?'up':v<0?'dn':'';
const cash=v=>v==null?'—':'<b class="'+tone(v)+'">'+(v>0?'+':'')+fmt(v)+'</b>';
const threshold=v=>'±'+v, interval={15:'15 分钟',30:'30 分钟',60:'1 小时'},pair=v=>Math.floor(v/100)+'/'+v%100;
const esc=s=>String(s).replace(/[&<>"]/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[m]));
let current=null, pointer=null;
function choose(f){
 current=f;pointer=null;
 const r=at(f.row);
 if(withOld){
  const k=r.base_id;
  $('paired').hidden=false;
  $('paired').innerHTML='同参数对照 · 上轮 #'+k+'　平仓 '+columns.old_trades[k]+' 笔　净额 '+cash(columns.old_net[k])+' USDT　胜率 '+pct(columns.old_wr[k])+'　最大回撤 '+pct(columns.old_dd[k])+
   '<br>加入 DMI 和 ADX 后　净额变化 '+cash(r.delta_net)+' USDT　胜率变化 '+cash(r.delta_wr)+' 个百分点　回撤变化 '+(r.delta_dd>0?'+':'')+fmt(r.delta_dd)+' 个百分点';
 }
 $('profile').textContent='#'+r.id+' · '+f.label;
 $('detail').href=$('tradePage').href='trades.html#'+f.id;
 $('detail').textContent='查看 #'+f.id+' 逐笔 K 线与交易明细 →';
 $('more').value=f.id;
 for(const b of $('tabs').children)b.setAttribute('aria-pressed',String(b.dataset.id===f.id));
 $('params').textContent=[interval[r.tf], '高斯 '+r.period+' 周期 / '+r.poles+' 极 / '+r.mult.toFixed(3)+' 倍',
  'MACD '+pair(r.macd),'CCI '+r.cci+' 周期 / '+threshold(r.limit),'顺向 DI 差 ≥ '+r.di,'ADX > '+r.adx,r.rr+'R','止损距离 '+r.stop+'% 至 8%（不含）'].join('　·　');
 const metrics=[['五年净盈亏 · USDT',cash(r.net)],['净胜率',pct(r.wr)],['已平仓 / 净赢',r.trades+' / '+r.wins],
  ['最大回撤',pct(r.dd)],['最长连赢 / 连亏',r.mw+' / '+r.ml],['仅首单净额 · USDT',cash(r.base_net)]];
 $('metrics').innerHTML=metrics.map(([label,v])=>'<div><small>'+label+'</small><strong>'+v+'</strong></div>').join('');
 const years=[r.y1,r.y2,r.y3,r.y4,r.y5],mx=Math.max(...years.map(Math.abs),1);
 $('years').textContent='盈利 '+years.filter(n=>n>0).length+' / 5 年';
 $('annual').innerHTML=years.map((v,i)=>'<div><span>'+(2021+i)+'–'+(22+i)+'</span><div class="track"><i class="'+tone(v)+
  '" style="'+(v<0?'right':'left')+':50%;width:'+Math.abs(v)*50/mx+'%"></i></div>'+cash(v)+'</div>').join('');
 draw();
}
const cv=$('chart'),tip=$('tip'),date=i=>new Date(Date.UTC(2021,11,22)+i*86400000).toISOString().slice(0,10);
function draw(px){
 if(!current)return;
 const a=current.daily,w=cv.clientWidth,h=cv.clientHeight,ratio=window.devicePixelRatio||1;
 if(w<90||!a.length)return;
 const last=a.length-1,cut=Math.min(last,1461),loI=$('range').value==='2'?cut:0,hiI=$('range').value==='1'?cut:last;
 const sample=a.slice(loI,hiI+1),hi=Math.max(...sample,10000),lo=Math.min(...sample,10000),gap=Math.max(1,(hi-lo)*0.08);
 const left=60,right=w-27,span=Math.max(1,hiI-loI),X=i=>left+(right-left)*(i-loI)/span,Y=v=>15+(h-42)*(hi+gap-v)/(hi-lo+2*gap);
 cv.width=w*ratio;cv.height=h*ratio;
 const g=cv.getContext('2d'),style=getComputedStyle(document.body),color=name=>style.getPropertyValue('--'+name);
 g.scale(ratio,ratio);g.font='11px system-ui';g.fillStyle=color('muted');g.textAlign='right';
 function line(x,y,u,v,c='line',dash=[]){
  g.strokeStyle=color(c);g.lineWidth=1;g.setLineDash(dash);g.beginPath();g.moveTo(x,y);g.lineTo(u,v);g.stroke();g.setLineDash([]);
 }
 for(let k=0;k<5;k++){const v=lo-gap+(hi-lo+2*gap)*k/4;line(left,Y(v),right,Y(v));g.fillText(Math.round(v).toLocaleString(),left-8,Y(v)+4)}
 g.textAlign='center';
 const n=w<500?2:5;
 for(let k=0;k<=n;k++){let j=loI+Math.round((hiI-loI)*k/n);g.fillText(date(j).slice(0,7),X(j),h-6)}
 line(left,Y(10000),right,Y(10000),'muted',[5,4]);
 g.strokeStyle=color('blue');g.lineWidth=1.65;g.beginPath();
 for(let i=loI;i<=hiI;i++)g.lineTo(X(i),Y(a[i]));
 g.stroke();
 if(px!=null)pointer=loI+Math.round((px-left)*span/(right-left));
 tip.hidden=pointer===null;
 if(pointer===null)return;
 const i=pointer=Math.max(loI,Math.min(hiI,pointer)),x=X(i),y=Y(a[i]);
 line(x,12,x,h-27,'muted',[3,3]);g.beginPath();g.fillStyle=color('blue');g.arc(x,y,4,0,Math.PI*2);g.fill();
 tip.innerHTML=date(i)+' 00:00<br><b>'+fmt(a[i])+' USDT</b>';
 tip.style.left=Math.min(w-tip.offsetWidth,Math.max(0,x+(x>w/2?-tip.offsetWidth-10:10)))+'px';
}
cv.onpointermove=e=>draw(e.offsetX);cv.onpointerleave=cv.onblur=()=>{pointer=null;draw()};
cv.onkeydown=e=>{if(['ArrowLeft','ArrowRight'].includes(e.key)){e.preventDefault();pointer=(pointer??current.daily.length)+(e.key==='ArrowRight'?1:-1);draw()}};
$('range').onchange=()=>{pointer=null;draw()};
window.onresize=()=>draw();matchMedia('(prefers-color-scheme: dark)').onchange=()=>draw();
for(const f of focus)$('more').add(new Option('#'+f.id+' · '+f.label,f.id));
$('more').onchange=()=>choose(selected.get($('more').value));
for(const f of focus.slice(0,5)){
 const b=document.createElement('button');b.dataset.id=f.id;b.textContent=f.label+' · #'+f.id;
 b.onclick=()=>choose(f);$('tabs').appendChild(b);
}
if(focus.length)choose(selected.get(location.hash.slice(1))||focus[0]);else $('picked').hidden=true;

const filters=['tf','period','poles','stop','mult','macd','cci','limit','rr','di','adx'];
const format={tf:v=>interval[v],macd:pair,di:v=>'≥ '+v,adx:v=>'> '+v,limit:threshold,mult:v=>v.toFixed(3),stop:v=>v+'%',rr:v=>v+'R'};
for(const key of filters){
 const list=[...new Set(columns[key])].sort((a,b)=>a-b);
 $(key).add(new Option('全部',''));
 for(const code of list){
  const v=code/scales[key];
  $(key).add(new Option(format[key]?format[key](v):v,v));
 }
}
const cols=[
 ['id','编号',v=>selected.has(String(v))?'<button data-focus="'+v+'">★ '+v+'</button>':v],
 ['tf','周期',format.tf],['net','净盈亏',cash],['wr','净胜率',pct],['trades','平仓'],['dd','最大回撤',pct],['years','盈利年数'],
 ['di','顺向 DI 差',format.di],['adx','ADX',format.adx],['cci','CCI 周期'],['limit','CCI 阈值',threshold],
 ['period','高斯周期'],['poles','极点'],['mult','倍数',format.mult],['macd','MACD',pair],
 ['rr','目标',format.rr],['stop','止损下限',format.stop],['base_id','上轮组号'],
 ...(withOld?[['delta_net','净盈亏变化',cash],['delta_wr','胜率变化 · 百分点',cash],['delta_dd','回撤变化 · 百分点',v=>(v>0?'+':'')+fmt(v)]]:[]),
 ['pf','利润因子',fmt],['mw','连赢'],['ml','连亏'],['wins','净赢笔数'],
 ...[1,2,3,4,5].map(i=>['y'+i,(2020+i)+'–'+(21+i),cash]),
 ['base_net','仅首单净额',cash],['adds','加码笔数'],['add_net','加码单净额',cash],['train_net','前四年独测',cash],['train_wr','前四年胜率',pct],['train_trades','前四年平仓'],
 ['test_net','末年独测',cash],['test_wr','末年独测胜率',pct],['test_trades','末年独测平仓'],
 ['stress_net','每边额外 3 bp 后',cash],['settled','已平净额',cash],['fees','已平手续费',fmt],['funding','已平净付资金费',fmt],
 ['open','未平仓'],['dual','双触发'],['unresolved','按止损优先']
];
let sort='net',direction=-1,filtered=[],page=1;
const size=50,buffer=new Uint32Array(nRows);
function refresh(){
 const checks=[];
 for(const key of filters){
  const val=$(key).value;
  if(val!=='')checks.push([columns[key],Math.round(+val*scales[key])]);
 }
 for(const [input,key] of [['search','id'],['old','base_id']]){
  const val=$(input).value.trim().replace(/^#/,'');
  if(val)checks.push([columns[key],Number(val)]);
 }
 const min=Number($('win').value),max=$('drawdown').value?Number($('drawdown').value):Infinity,pos=$('positive').checked,every=$('every').checked;
 const {net,wr,dd,years,id}=columns;
 let count=0,profits=0;
 scan:for(let i=0;i<nRows;i++){
  if((pos&&net[i]<=0)||(every&&years[i]!==5)||wr[i]<min||dd[i]>max)continue;
  for(let j=0;j<checks.length;j++)if(checks[j][0][i]!==checks[j][1])continue scan;
  buffer[count++]=i;
  if(net[i]>0)profits++;
 }
 filtered=buffer.subarray(0,count);
 const key=columns[sort];
 filtered.sort((a,b)=>direction*(key[a]-key[b])||net[b]-net[a]||wr[b]-wr[a]||id[a]-id[b]);
 $('head').innerHTML='<tr>'+cols.map(([k,label])=>{
  const attr=k===sort?' aria-sort="'+(direction<0?'descending':'ascending')+'"':'';
  const arrow=k===sort?(direction<0?' ↓':' ↑'):'';
  return '<th'+attr+'><button data-sort="'+k+'">'+label+arrow+'</button></th>';
 }).join('')+'</tr>';
 $('count').textContent=count.toLocaleString()+' / '+nRows.toLocaleString()+' 组　·　盈利 '+profits.toLocaleString()+' 组';
 show(1);
}
function show(index){
 const pages=Math.ceil(filtered.length/size)||1;page=Math.min(pages,Math.max(1,Math.floor(index)||1));
 $('page').value=page;$('page').max=pages;$('total').textContent='共 '+pages+' 页';
 $('prev').disabled=page===1;$('next').disabled=page===pages;
 const displayed=Array.from(filtered.subarray((page-1)*size,page*size),at);
 $('body').innerHTML=displayed.map(r=>'<tr>'+cols.map(([k,label,fn])=>
  '<td>'+(r[k]==null?'—':fn?fn(r[k]):esc(r[k]))+'</td>').join('')+'</tr>').join('')||
  '<tr><td colspan="'+cols.length+'">没有匹配的组合，请更改筛选条件。</td></tr>';
 $('scroll').scrollTop=0;
}
$('head').onclick=e=>{
 const key=e.target.dataset.sort;if(!key)return;
 direction=sort===key?-direction:key==='dd'||key==='id'||key==='delta_dd'?1:-1;sort=key;refresh();
};
$('body').onclick=e=>{
 const f=selected.get(e.target.dataset.focus);
 if(f){choose(f);$('picked').scrollIntoView({block:'start'})}
};
$('prev').onclick=()=>show(page-1);$('next').onclick=()=>show(page+1);
$('page').onchange=e=>show(Number(e.target.value));
$('filters').oninput=$('positive').onchange=$('every').onchange=refresh;
$('reset').onclick=()=>{
 for(const key of filters.concat('win','search','old','drawdown'))$(key).value='';
 $('positive').checked=$('every').checked=false;direction=-1;sort='net';refresh();
};
refresh();
</script></body></html>"""


if __name__ == "__main__":
    main()
