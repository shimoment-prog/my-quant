# -*- coding: utf-8 -*-
"""Rebuild the full indicator stack from native 15m prices for offline trade review."""

import csv
import json
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
LIB = HERE.parents[2] / "vendor/lightweight-charts"
FIELDS = ("组号 交易号 方向 阶段 CCI极值时间 关键K开始时间 进场时间 参考价 成交价 止盈价 止损价 "
          "止损距离% 出场时间或区间 出场价 出场原因 双触发判定 净盈亏 胜负 平仓后余额 期末持仓净浮盈亏 "
          "高斯中轨 同侧外轨 上一根DIF DIF 上一根CCI CCI 手续费 净资金费支出 +DI −DI 顺向DI差 ADX").split()


def build():
    groups = json.loads((OUT / "selected.json").read_text())
    cfg = {str(g["id"]): g for g in groups}
    ledger = {key: [] for key in cfg}
    with (OUT / "trade-ledger.csv").open(encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            uid = r["组号"]
            assert r["周期"] == cfg[uid]["tf"]
            ledger[uid].append([r[k] for k in FIELDS])
    for key, g in cfg.items():
        assert len(ledger[key]) == g["trades"] + g["open"]
    bars = []
    start = int(datetime.fromisoformat("2021-12-08T00:00:00+08:00").timestamp())
    with (HERE.parent / "five_year/data/candles-15m.csv").open() as f:
        for i, b in enumerate(csv.DictReader(f)):
            assert int(b["open_time"]) == (start + i * 900) * 1000
            bars.extend(round(float(b[k]) * 100) for k in ("open", "high", "low", "close"))
    assert len(bars) == 176640 * 4
    payload = json.dumps([groups, ledger, bars, start], ensure_ascii=False, separators=(",", ":"))
    library = (LIB / "lightweight-charts-4.2.3.js").read_text()
    page = PAGE.replace("__LIB__", library).replace("__DATA__", payload.replace("<", "\\u003c"))
    page = page.replace("__LICENSE__", (LIB / "LICENSE").read_text().replace("<", "&lt;"))
    (OUT / "trades.html").write_text(page, encoding="utf-8")
    print(len(groups), sum(map(len, ledger.values())), len(bars) // 4)


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ETHUSDT · 高斯突破 + MACD 4C + CCI + DMI 逐笔复盘</title>
<style>
:root{color-scheme:light dark;--paper:#fff;--bg:#f3f6fa;--text:#13263b;--muted:#52667d;--line:#dbe4ee;--blue:#225fbe;--up:#007659;--dn:#b33a49;--adx:#7847b6;--tint:#edf4ff}
@media(prefers-color-scheme:dark){:root{--bg:#0d1825;--paper:#14253a;--text:#eef5ff;--muted:#b5c7da;--line:#30445c;--blue:#86b8ff;--up:#62e2ba;--dn:#ff9a9f;--adx:#cea3ff;--tint:#203653}}
*{box-sizing:border-box}body{background:var(--bg);color:var(--text);font:14px/1.55 system-ui,"PingFang SC",sans-serif;font-variant-numeric:tabular-nums;margin:0}
main{width:min(1450px,95%);margin:auto;padding:20px 0 44px}header,.row,nav{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
h1,h2,p{margin:0}h1{font-size:24px}h2{font-size:17px}small,p,footer{font-size:13px;color:var(--muted)}
a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}
section{background:var(--paper);border:1px solid var(--line);border-radius:13px;padding:15px 19px;margin:12px 0}
nav a,button,select{border:1px solid var(--line);background:var(--paper);color:var(--text);font:inherit;cursor:pointer;padding:6px 9px;border-radius:7px;max-width:100%}
select{min-width:90px}button:disabled{opacity:.4;cursor:default}nav a:first-child{background:#205aaa;color:#fff;border-color:#205aaa}
#group,#trade{max-width:min(100%,455px)}.up{color:var(--up)}.dn{color:var(--dn)}#config,#key{margin-top:8px}
#key{display:flex;flex-wrap:wrap;gap:6px 16px;border-block:1px solid var(--line);padding:10px 0;font-size:14px}
#legend,#indicators{font-size:13px;min-height:22px;display:flex;flex-wrap:wrap;gap:2px 16px}
#legend{margin-top:8px}#indicators{margin-bottom:5px}#legend span,#indicators span{white-space:nowrap}.adx{color:var(--adx)}
#chart{width:100%;height:clamp(610px,74vh,930px)}
#details{margin-top:7px}#totals{font-weight:600;color:var(--text)}
.scroll{overflow:auto;max-height:425px;margin-top:10px;border-top:1px solid var(--line)}
table{border-spacing:0;white-space:nowrap;text-align:right;font-size:13px;width:100%}
td,th{padding:8px 10px;border-bottom:1px solid var(--line)}th{position:sticky;top:0;background:var(--paper);color:var(--muted);z-index:2}
td:first-child,th:first-child{position:sticky;left:0;background:var(--paper);text-align:left;z-index:1}th:first-child{z-index:3}
tbody tr{cursor:pointer}tr.active td,tr:hover td{background:var(--tint)}td button{color:var(--blue);border:0;background:none;padding:0}
pre{white-space:pre-wrap;font-size:12px}.row+footer{margin-top:8px}
@media(max-width:700px){section{padding:11px}h1{font-size:21px}main{padding-top:12px}#group,#trade{width:100%}nav{width:100%}}
</style></head><body><main>
<header><div><small>币安 ETHUSDT 永续　/　2021.12.22 — 2026.12.22　/　北京时间</small><h1>高斯通道突破加码 · MACD 4C + CCI + DMI 逐笔复盘</h1></div>
<nav><a href="index.html">← 参数比较</a><a href="trade-ledger.csv" download>完整账单 CSV</a></nav></header>
<section><div class="row"><select id="group" aria-label="选择参数组合"></select><p id="totals"></p></div><p id="config"></p></section>
<section><div class="row">
<nav><select id="outcome" aria-label="盈亏筛选"><option value="">全部结果</option><option>Win</option><option>Loss</option><option value="Open">未平仓</option></select>
<select id="phase" aria-label="交易阶段"><option value="">全部阶段</option><option>首单</option><option>加码</option></select><select id="side" aria-label="交易方向"><option value="">全部方向</option><option value="多">做多</option><option value="空">做空</option></select><small id="count"></small></nav>
<nav><button id="prev">上一笔</button><select id="trade" aria-label="选择交易"></select><button id="next">下一笔</button><button id="reset">定位交易</button></nav>
</div><div id="key"></div><div id="legend"></div><div id="indicators"></div><div id="chart"></div><p id="details"></p>
<footer>横轴为 K 线开始时间。开仓箭头指向关键 K，进场时间取该 K 收盘。主图虚线表示成交价、止盈和止损。下方依次为 DIF 四色柱、CCI 和 DMI。CCI 虚线标记正负阈值，主图 CCI 圆点标记加码前的首次极值。DMI 中<span class="up">绿线为 +DI</span>，<span class="dn">红线为 −DI</span>，<span class="adx">紫线为 ADX</span>，虚线标记 ADX 下限。顺向 DI 差按当前选定交易方向计算。移动光标查看指标，缩放或拖动查看附近行情。</footer></section>
<section><div class="row"><h2>交易明细 <small>· USDT</small></h2><small>点击任意一行查看该笔交易</small></div>
<div class="scroll" id="scroll"><table><thead><tr>
<th>编号</th><th>方向</th><th>阶段</th><th>进场时间</th><th>成交价</th><th>止盈</th><th>止损</th><th>结果</th><th>已平净额</th><th>平仓后余额</th>
<th>顺向 DI 差</th><th>ADX</th><th>+DI</th><th>−DI</th><th>前一根 DIF</th><th>DIF</th><th>前一根 CCI</th><th>CCI</th><th>CCI 极值确认时间</th><th>出场时间或区间</th><th>出场价</th><th>手续费</th><th>净付资金费</th>
</tr></thead><tbody id="body"></tbody></table></div></section>
<footer>图表使用 <a href="https://www.tradingview.com/" target="_blank" rel="noopener">TradingView Lightweight Charts™</a> 4.2.3，© 2025 TradingView, Inc.。历史回测仅供研究，未模拟排队、真实延迟或强平。
<details><summary>Apache License 2.0</summary><pre>__LICENSE__</pre></details></footer>
</main><script>__LIB__</script><script>
const [groups,ledger,raw,start]=__DATA__;
const $=id=>document.getElementById(id),steps={'15m':1,'30m':2,'1h':4};
const format=new Intl.NumberFormat('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
const fmt=v=>v===''||v==null?'—':format.format(+v),dt=v=>v.replaceAll('T',' ').replaceAll('+08:00','');
const precise=v=>v===''||v==null?'—':(+v).toFixed(4);
const epoch=s=>Date.parse(s.split(' — ')[0])/1000;
const local=t=>new Date(t*1000).toISOString().slice(0,16).replace('T',' ');
const color=k=>getComputedStyle(document.body).getPropertyValue('--'+k).trim();
function compute(g){
 const n=steps[g.tf],sec=n*900,m=new Float64Array(g.poles),w=new Float64Array(g.poles),bars=[];
 const beta=(1-Math.cos(2*Math.PI/g.period))/(1.414**(2/g.poles)-1),alpha=Math.sqrt(beta*beta+2*beta)-beta;
 const prices=new Float64Array(raw.length/(4*n));
 let prev=raw[4*n-1]/100,fast=prev,slow=prev;
 let priorHigh=0,priorLow=0,range=0,up=0,down=0,adx=0;
 for(let j=0;j<raw.length;j+=4*n){
  const open=raw[j]/100,close=raw[j+4*n-1]/100;
  let high=raw[j+1]/100,low=raw[j+2]/100;
  for(let k=j+4;k<j+4*n;k+=4){high=Math.max(high,raw[k+1]/100);low=Math.min(low,raw[k+2]/100)}
  let mid=(high+low+close)/3,tr=Math.max(prev,high)-Math.min(prev,low);
  const index=bars.length,from=index-g.cci+1;
  // Wilder DMI(14) on integer cents so equal up/down moves remain ties.
  const h=Math.round(high*100),l=Math.round(low*100),pc=Math.round(prev*100);
  const u=index?h-priorHigh:0,v=index?priorLow-l:0,decay=index<14?1:13/14;
  range=decay*range+Math.max(h,pc)-Math.min(l,pc);
  up=decay*up+(u>v&&u>0?u:0);down=decay*down+(v>u&&v>0?v:0);
  const plus=range?100*up/range:0,minus=range?100*down/range:0;
  const dx=(up+down)?100*Math.abs(up-down)/(up+down):0;
  if(index>=13&&index<=26)adx+=dx/14;
  else if(index>26)adx+=(dx-adx)/14;
  priorHigh=h;priorLow=l;
  prices[index]=mid;
  let cci=null;
  if(from>=0){
   let mean=0,dev=0;
   for(let k=from;k<=index;k++)mean+=prices[k];
   mean/=g.cci;
   for(let k=from;k<=index;k++)dev+=Math.abs(prices[k]-mean);
   if(dev>0)cci=(mid-mean)/(.015*(dev/g.cci));
  }
  for(let k=0;k<g.poles;k++){
   m[k]+=alpha*(mid-m[k]);w[k]+=alpha*(tr-w[k]);mid=m[k];tr=w[k];
  }
  fast+=2/(g.fast+1)*(close-fast);slow+=2/(g.slow+1)*(close-slow);prev=close;
  bars.push({time:start+j/4*900+28800,open,high,low,close,mid,upper:mid+g.mult*tr,lower:mid-g.mult*tr,dif:fast-slow,cci,plus,minus,adx});
 }
 for(const t of ledger[g.id]){
  const i=(epoch(t[5])-start)/sec,b=bars[i],d=t[2]==='多'?1:-1,near=(a,v)=>Math.abs(a-Number(v))<1e-6;
  if(t[4]){
   const extreme=(epoch(t[4])-start)/sec-1;
   if(!(extreme<i&&bars[extreme]&&d*bars[extreme].cci>g.limit-1e-7))throw Error('加码极值核对失败 #'+g.id+' / '+t[1]);
  }
  if(!b||epoch(t[6])!==epoch(t[5])+sec||!near(b.close,t[7])||!near(b.mid,t[20])||
     !near(t[2]==='多'?b.upper:b.lower,t[21])||!near(bars[i-1].dif,t[22])||!near(b.dif,t[23])||
     !near(bars[i-1].cci,t[24])||!near(b.cci,t[25])||
     !near(b.plus,t[28])||!near(b.minus,t[29])||!near(d*(b.plus-b.minus),t[30])||!near(b.adx,t[31]))throw Error('关键 K 核对失败 #'+g.id+' / '+t[1]);
 }
 return bars;
}

const host=$('chart'),chart=LightweightCharts.createChart(host,{
 autoSize:true,layout:{background:{color:color('paper')},textColor:color('muted')},
 grid:{vertLines:{color:color('line')},horzLines:{color:color('line')}},
 localization:{locale:'zh-CN',timeFormatter:local},
 timeScale:{timeVisible:true,secondsVisible:false,minBarSpacing:0.02},
 rightPriceScale:{scaleMargins:{top:.075,bottom:.54}}
});
let group,bars,filtered,pos,selectedBar,lines=[],bounds;
const options={lastValueVisible:false,priceLineVisible:false};
const candles=chart.addCandlestickSeries({...options,upColor:'#109d83',downColor:'#da4659',borderVisible:false,wickUpColor:'#109d83',wickDownColor:'#da4659',
 autoscaleInfoProvider:base=>{
  const out=base();
  if(out&&bounds){out.priceRange.minValue=Math.min(...bounds,out.priceRange.minValue);out.priceRange.maxValue=Math.max(...bounds,out.priceRange.maxValue)}
  return out;
 }});
const channels=['upper','mid','lower'].map((key,i)=>[key,chart.addLineSeries({...options,color:i===1?'#d59222':color('blue'),lineWidth:i===1?2:1,crosshairMarkerVisible:false})]);
const macd=chart.addHistogramSeries({...options,priceScaleId:'dif',base:0});
macd.priceScale().applyOptions({scaleMargins:{top:.51,bottom:.38}});
const cci=chart.addLineSeries({...options,priceScaleId:'cci',lineWidth:2,color:color('blue'),autoscaleInfoProvider:base=>{
 const out=base();
 if(out&&group){
  out.priceRange.minValue=Math.min(-group.limit,out.priceRange.minValue);
  out.priceRange.maxValue=Math.max(group.limit,out.priceRange.maxValue);
 }
 return out;
}});
cci.priceScale().applyOptions({scaleMargins:{top:.65,bottom:.21}});
const guides=[-1,0,1].map(side=>cci.createPriceLine({price:side*200,axisLabelVisible:false,color:color(side?'muted':'line'),lineWidth:1,lineStyle:side?2:0}));
const dmi=[['plus','up'],['minus','dn'],['adx','adx']].map(([key,tone])=>[
 key,chart.addLineSeries({...options,priceScaleId:'dmi',lineWidth:key==='adx'?2:1,color:color(tone),autoscaleInfoProvider:base=>{
  const out=base();
  if(out&&group){
   out.priceRange.minValue=Math.min(0,out.priceRange.minValue);
   out.priceRange.maxValue=Math.max(group.adx,out.priceRange.maxValue);
  }
  return out;
 }})
]);
dmi[0][1].priceScale().applyOptions({scaleMargins:{top:.82,bottom:.02}});
const adxLevel=dmi[2][1].createPriceLine({price:25,axisLabelVisible:false,color:color('muted'),lineWidth:1,lineStyle:2});
function legend(b){
 if(!b){$('legend').textContent=$('indicators').textContent='';return}
 const side=filtered?.[pos]?.[2]||'多',lead=(side==='多'?1:-1)*(b.plus-b.minus);
 $('legend').innerHTML=[local(b.time),'开 '+fmt(b.open),'高 '+fmt(b.high),'低 '+fmt(b.low),'收 '+fmt(b.close),'高斯上轨 '+fmt(b.upper),'中轨 '+fmt(b.mid),'下轨 '+fmt(b.lower)].map(v=>'<span>'+v+'</span>').join('');
 $('indicators').innerHTML=[
  ['DIF',b.dif,''],['CCI',b.cci,''],['+DI',b.plus,'up'],['−DI',b.minus,'dn'],['ADX',b.adx,'adx'],[side+'单顺向 DI 差',lead,'']
 ].map(([label,value,tone])=>'<span class="'+tone+'">'+label+' '+precise(value)+'</span>').join('');
}
chart.subscribeCrosshairMove(e=>legend(e.time?bars[(e.time-start-28800)/(steps[group.tf]*900)]||selectedBar:selectedBar));
function choose(i){
 const t=filtered[i];pos=i;
 $('trade').value=String(i);$('prev').disabled=i<=0;$('next').disabled=i>=filtered.length-1;
 $('trade').disabled=$('reset').disabled=!t;
 $('body').querySelector('.active')?.classList.remove('active');
 lines.forEach(l=>candles.removePriceLine(l));lines=[];candles.setMarkers([]);bounds=null;
 if(!t){
  $('key').textContent='没有符合条件的交易';$('details').textContent='';selectedBar=null;legend(null);
  candles.setData([]);macd.setData([]);cci.setData([]);[...channels,...dmi].forEach(([k,s])=>s.setData([]));return;
 }
 const row=$('body').rows[i];row.classList.add('active');
 $('scroll').scrollTop=Math.max(0,i*row.offsetHeight-110);
 const sec=steps[group.tf]*900,key=(epoch(t[5])-start)/sec,long=t[2]==='多';
 const exit=t[12]?Math.floor((epoch(t[12])-start)/sec):bars.length-1;
 const reset=t[4]?(epoch(t[4])-start)/sec-1:key;
 const a=Math.max(reset-550,0),z=Math.min(exit+280,bars.length-1),windowBars=bars.slice(a,z+1);
 selectedBar=bars[key];bounds=[+t[9],+t[10]];
 candles.setData(windowBars.map(({time,open,high,low,close})=>({time,open,high,low,close})));
 [...channels,...dmi].forEach(([k,s])=>s.setData(windowBars.map(b=>({time:b.time,value:b[k]}))));
 macd.setData(windowBars.map((b,k)=>{
  const diff=b.dif-(bars[a+k-1]?.dif??0);
  return {time:b.time,value:b.dif,color:b.dif>=0?(diff>0?'#109d83':'#84cbbd'):(diff<0?'#da4659':'#eda6ac')};
 }));
 cci.setData(windowBars.map(b=>b.cci===null?{time:b.time}:{time:b.time,value:b.cci}));
 adxLevel.applyOptions({price:group.adx});
 guides.forEach((line,k)=>line.applyOptions({price:(k-1)*group.limit}));
 const markers=[{time:selectedBar.time,position:long?'belowBar':'aboveBar',shape:long?'arrowUp':'arrowDown',color:color(long?'up':'dn'),text:'开'+t[2]+' '+fmt(t[8])}];
 if(t[4])markers.unshift({time:bars[reset].time,position:long?'aboveBar':'belowBar',shape:'circle',text:'CCI '+precise(bars[reset].cci),color:color('blue')});
 if(t[12])markers.push({time:bars[exit].time,position:long?'aboveBar':'belowBar',shape:'circle',color:color(+t[16]>0?'up':'dn'),text:t[14]+' '+fmt(t[13])});
 candles.setMarkers(markers);
 lines=['进场','止盈','止损'].map((title,k)=>candles.createPriceLine({price:+t[8+k],title,color:color(['blue','up','dn'][k]),lineWidth:2,lineStyle:2,axisLabelVisible:true}));
 const pad=Math.max(32,Math.ceil((exit-reset)*.12));
 chart.timeScale().setVisibleLogicalRange({from:Math.max(0,reset-a-pad),to:exit-a+pad});
 legend(selectedBar);
 const items=['第 '+t[1]+' 笔 · '+t[3]+'开'+t[2],'进场 '+dt(t[6]),'成交 '+fmt(t[8]),'止盈 '+fmt(t[9]),'止损 '+fmt(t[10]),'止损距离 '+fmt(t[11])+'%',
  'DIF '+precise(t[22])+' → '+precise(t[23]),'CCI '+precise(t[24])+' → '+precise(t[25]),'+DI '+precise(t[28]),'−DI '+precise(t[29]),
  '顺向 DI 差 '+precise(t[30])+'（下限 '+group.di+'）','ADX '+precise(t[31])+'（须大于 '+group.adx+'）'];
 $('key').innerHTML=items.map(x=>'<span>'+x+'</span>').join('');
 $('details').textContent=(t[4]?'CCI 极值 '+precise(bars[reset].cci)+' 确认于 '+dt(t[4])+'　':'')+'关键 K 开始 '+dt(t[5])+'　收盘 '+fmt(t[7])+'　'+(t[12]?t[14]+' '+dt(t[12])+'　净盈亏 '+fmt(t[16]):'期末持仓净浮盈亏 '+fmt(t[19]))+' USDT　'+t[15];
}
function filter(){
 filtered=ledger[group.id].filter(t=>(!$('outcome').value||$('outcome').value===t[17])&&(!$('side').value||$('side').value===t[2])&&t[3].startsWith($('phase').value));
 $('count').textContent=filtered.length+' 笔';
 $('trade').replaceChildren(...filtered.map((t,i)=>new Option('#'+t[1]+' · '+dt(t[6])+' · '+t[2]+' · '+t[3]+' · '+t[17],i)));
 $('body').innerHTML=filtered.map((t,i)=>'<tr><td><button>#'+t[1]+'</button></td>'+[t[2],t[3],dt(t[6]),fmt(t[8]),fmt(t[9]),fmt(t[10]),t[17],fmt(t[16]),fmt(t[18]),precise(t[30]),precise(t[31]),precise(t[28]),precise(t[29]),precise(t[22]),precise(t[23]),precise(t[24]),precise(t[25]),dt(t[4])||"—",dt(t[12]),fmt(t[13]),fmt(t[26]),fmt(t[27])].map((v,k)=>'<td class="'+([6,7].includes(k)?t[17]==='Win'?'up':t[17]==='Loss'?'dn':'':'')+'">'+v+'</td>').join('')+'</tr>').join('');
 choose(0);
}
function load(){
 group=groups.find(g=>g.id===Number(location.hash.slice(1)))||groups[0];
 $('group').value=group.id;
 $('outcome').value=$('phase').value=$('side').value='';
 $('totals').textContent='五年净额 '+fmt(group.net)+' USDT　净胜率 '+fmt(group.wr)+'%　最大回撤 '+fmt(group.dd)+'%';
 $('config').textContent='高斯 '+group.period+' 周期 / '+group.poles+' 极 / '+group.mult.toFixed(3)+' 倍　MACD '+group.fast+'/'+group.slow+'　CCI '+group.cci+' 周期 / ±'+group.limit+'　DMI 14 / 顺向 DI 差 ≥ '+group.di+'　ADX 14 > '+group.adx+'　目标 '+group.rr+'R　止损距离 '+group.stop+'% 至 8%（不含）';
 bars=compute(group);filter();
}
for(const g of groups)$('group').add(new Option('#'+g.id+' · '+g.tf+' · '+g.label,g.id));
$('group').onchange=e=>location.hash=e.target.value;window.onhashchange=load;
$('outcome').onchange=$('phase').onchange=$('side').onchange=filter;
$('trade').onchange=e=>choose(+e.target.value);$('prev').onclick=()=>choose(pos-1);$('next').onclick=()=>choose(pos+1);
$('reset').onclick=()=>choose(pos);
$('body').onclick=e=>{const row=e.target.closest('tr');if(row){choose(row.sectionRowIndex);$('trade').closest('section').scrollIntoView()}};
load();
</script></body></html>"""


if __name__ == "__main__":
    build()

