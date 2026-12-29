"""Local interactive index for the commodity sweep. No requests on page load."""

import json
from markets import HERE
from run import read

data = read(HERE / "summary.json")
template = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>黄金、白银和原油 · 双肯特纳逆势回测</title>
<style>
:root{color-scheme:light;--bg:#f4f6f8;--surface:#fff;--ink:#172841;--mute:#56697f;--line:#dce3eb;--accent:#1858ab;--on:#eaf2ff;--win:#00755b;--loss:#b03645;--tag:#966105;--warn:#fff5dd}
*{box-sizing:border-box}
body{font:14px/1.55 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft Yahei",sans-serif;font-variant-numeric:tabular-nums;background:var(--bg);color:var(--ink);margin:0}
main{max-width:1460px;padding:32px 42px 46px;margin:auto}
header,.row,.middle,.top,.line,.actions,nav,.cluster{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
header,.row,.middle,.top,.line{justify-content:space-between}
header{margin:0 0 22px}
h1,h2,p{margin:0} h1{font-size:clamp(23px,2.3vw,32px);line-height:1.35;letter-spacing:-.04em;margin:7px 0 6px}
h2{font-size:18px}p,small,.muted,footer,summary{color:var(--mute)}small{font-size:12px}
.kicker{font-weight:650;letter-spacing:.09em;color:var(--accent);font-size:12px}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
button,select,.btn{font:inherit;color:var(--ink);cursor:pointer;border:1px solid var(--line);background:var(--surface);border-radius:8px;min-height:35px;padding:7px 12px}
button:hover,.btn:hover,select:hover{border-color:var(--accent);text-decoration:none}
button:focus-visible,a:focus-visible,select:focus-visible{outline:3px solid #529af6;outline-offset:2px}
.primary{background:#1858ab;color:white;border-color:#1858ab}
.cardgrid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin:13px 0 21px}
.card{display:block;padding:16px 18px;text-align:left;border-radius:13px;background:var(--surface)}
.card[aria-pressed=true]{border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent)}
.card .line{gap:5px}.card strong{font-size:17px}.card .money{font-weight:680;font-size:24px;letter-spacing:-.03em}
.line.spaced{margin:12px 0 3px}
.card small{display:block} .card .params{font-weight:600;margin-top:7px}
.card .end{border-top:1px solid var(--line);padding-top:9px;margin-top:11px;font-size:13px}
.card svg{width:33%;height:38px;min-width:66px;max-width:116px}
.positive{color:var(--win)}.negative{color:var(--loss)}
.row{margin-top:15px}.controls{padding:3px;display:flex;gap:2px;border-radius:9px;background:var(--line);flex-wrap:wrap}
.controls button{font-size:13px;border:0;min-height:29px;padding:5px 12px;color:var(--mute);background:transparent}
.controls button[aria-pressed=true]{color:var(--accent);background:var(--surface);font-weight:650}
.panel{background:var(--surface);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.top{padding:19px 20px 8px}.middle{padding:8px 20px 14px;gap:8px}.top p{font-size:13px;margin-top:4px}.middle select,.middle .btn{padding:6px 9px;font-size:13px}
.tip{font-size:13px;padding:10px 14px;background:var(--on);border-radius:7px;margin:0 20px 16px;color:var(--ink);line-height:1.8}
.tip a{font-weight:600}.tip .warning{color:var(--tag);background:var(--warn);border-radius:5px;display:inline-block;padding:1px 6px;margin-left:6px}
.table{overflow:auto;max-height:810px;border-top:1px solid var(--line)}
table{width:100%;font-size:13px;text-align:right;white-space:nowrap;border-collapse:separate;border-spacing:0}
th,td{padding:11px 10px;border-bottom:1px solid var(--line);background:var(--surface)}
th{position:sticky;top:0;z-index:2;background:var(--bg);font-weight:500;color:var(--mute)}
td:first-child,th:first-child{text-align:left;position:sticky;left:0;padding-left:20px;z-index:1;box-shadow:1px 0 var(--line)}
th:first-child{z-index:3}th:last-child,td:last-child{padding-right:20px}
th button{border:none;padding:0;font-weight:500;font-size:13px;background:none;min-height:0;color:inherit}
th button:hover,th[aria-sort=ascending],th[aria-sort=descending]{color:var(--accent)}
tbody tr:hover td{background:var(--on)} td b{font-weight:650}
td a{font-weight:550}td a+a{margin-left:10px}.idx{display:inline-block;font-size:12px;color:var(--mute);width:23px}
td.val a{text-decoration:underline;text-underline-offset:3px;text-decoration-color:var(--line)}
.tag{font-size:12px;color:var(--tag);background:var(--warn);border-radius:4px;padding:3px 6px}
.thin{font-size:13px;color:var(--mute)}.bottom{padding:13px 20px;font-size:13px}
footer{font-size:13px;line-height:1.8;margin:17px 2px}footer p{margin:7px 0}footer .actions{margin:13px 0}
.cluster{gap:8px} label{cursor:pointer} input{accent-color:var(--accent)}
@media (max-width:1070px){main{padding:20px}.cardgrid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:620px){main{padding:15px 11px}header{gap:10px}.cardgrid{gap:8px}.card{padding:12px 10px}.card .money{font-size:20px}.card svg{display:none}.card strong{font-size:15px}.card small,.card .end{font-size:11px}.card .params{font-size:12px}.top,.middle{padding:13px 10px}.tip{margin:2px 10px 12px}.controls button{padding:5px 8px;font-size:12px}.actions{gap:6px}.btn,button,select{font-size:13px;padding:7px 9px}td:first-child,th:first-child{padding-left:9px}.idx{display:none}.middle .cluster{flex-wrap:wrap}.bottom{padding:10px}}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#0e141d;--surface:#161f2d;--line:#2b394d;--ink:#ecf2fc;--mute:#a3b3cb;--accent:#8cbcff;--on:#1c304b;--win:#48d4aa;--loss:#ff8b99;--tag:#f8bb5c;--warn:#3c3020}}
</style></head>
<body><main>
<header><div><div class="kicker">BINANCE &nbsp; / &nbsp; USDT 永续 &nbsp; / &nbsp; 1 小时</div>
<h1>黄金、白银和原油 · 双肯特纳逆势</h1>
<p>目标区间 2025-12-23 08:00 至 2026-12-23 08:00（北京时间） · 每个合约 28 组参数</p></div>
<nav class="actions"><a class="btn" href="all-trades.csv" download>主表逐笔 CSV</a><a class="btn primary" href="report.html" target="_blank" rel="noopener">阅读回测报告 ↗</a></nav></header>
<div class="row"><div class="cluster"><h2>各品种净盈亏第一名</h2><span class="thin">点选品种查看全部参数</span></div>
<div id="modes" class="controls" aria-label="交易时段"></div></div>
<div id="cards" class="cardgrid"></div>
<section class="panel">
<div class="top"><div><h2 id="title"></h2><p id="range"></p></div><div class="controls" id="views" aria-label="对比方式"></div></div>
<div class="middle"><div id="filters" class="cluster">
<select id="length" aria-label="通道周期"><option value="">全部周期</option></select>
<select id="multiple" aria-label="轨道倍数"><option value="">全部倍数</option><option value="2">2 / 3</option><option value="2.5">2.5 / 3.5</option><option value="2.75">2.75 / 3.75</option><option value="3">3 / 4</option></select>
<select id="result" aria-label="盈亏筛选"><option value="">全部盈亏</option><option value="positive">仅盈利</option><option value="negative">仅亏损</option></select>
<button class="btn" id="reset">重置</button></div>
<div class="cluster"><span class="thin" id="count" aria-live="polite"></span><a class="btn" id="download" href="all-cases.csv" download>参数 CSV ↓</a></div></div>
<div class="tip" id="note"></div>
<div class="table" tabindex="0"><table aria-label="各组回测结果"><thead id="head"></thead><tbody id="rows"></tbody></table></div>
<p class="bottom" id="guide"></p>
</section>
<footer>
<p><b>数据覆盖</b>　只有黄金覆盖完整一年。白银首根为 2026-01-07 18:00，原油为 2026-04-01 17:00。为了保留黄金全年交易，主表统一预热 280 根。原 Top 30 对照预热 744 根，起点会后移。共同区间从 2026-05-02 17:00 同时空仓开始，截止时间不计入。</p>
<p><b>计算方法</b>　每个账户初始 10,000 USDT，固定保证金 400 USDT，10 倍杠杆，单边手续费 0.05%。EMA 与 Wilder ATR 同周期，出蓝轨后收回橙轨且方向符合时入场，止盈止损为 1∶1，未加 DMI 或 ADX。同一根 K 线内先后不明时按止损处理。</p>
<p><b>阅读结果</b>　金额单位为 USDT，期末净盈亏含浮盈亏及已付费用。净胜率按盈利平仓笔数除以全部平仓笔数计算。组合各账户独立，最大回撤以每小时收盘权益之和计算。图中小折线从本金开始，按各自的 UTC 月末权益绘制。未计资金费、额外滑点和强平，结果属于样本内筛选。</p>
<div class="actions"><a download href="all-cases.csv">主表 112 组</a><a download href="prior-cases.csv">744 根对照 112 组</a><a download href="common-cases.csv">共同区间 112 组</a><a download href="oil.csv">两种原油合计</a><a download href="ranking.csv">四合约合计</a></div>
</footer>
</main>
<script id="json" type="application/json">__DATA__</script>
<script>
'use strict';
const $=id=>document.getElementById(id), db=JSON.parse($('json').textContent);
const names=db.markets,syms=Object.keys(names);
let mode='available',symbol=syms[0],view='asset',order='net',desc=true;
const money=x=>(x>0?'+':'')+x.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const pct=x=>x.toFixed(2)+'%';
const color=n=>n>0?'positive':n<0?'negative':'';
const amount=x=>'<b class="'+color(x)+'">'+money(x)+'</b>';
const link=(path,text)=>'<a target="_blank" rel="noopener" href="'+path+'">'+text+'</a>';
const count=rows=>rows.filter(t=>t.net>0).length;
const control=(label,value,key,current)=>'<button data-'+key+'="'+value+'" aria-pressed="'+(value===current)+'">'+label+'</button>';
for(let p=30;p<=90;p+=10)$('length').add(new Option('周期 '+p,p));
function spark(r){
 const a=[10000,...r.months],mi=Math.min(...a),hi=Math.max(...a),y=v=>3+31*(hi-v)/(hi-mi||1);
 return '<svg viewBox="0 0 100 38" class="'+color(r.net)+'" aria-hidden="true"><path d="M1 '+y(10000)+'H99" stroke="currentColor" opacity=".36" stroke-dasharray="3 3"/><polyline points="'+a.map((v,i)=>(2+96*i/(a.length-1))+','+y(v)).join(' ')+'" stroke="currentColor" stroke-width="2" fill="none" stroke-linejoin="round"/><circle fill="currentColor" cx="98" cy="'+y(a.at(-1))+'" r="2"/></svg>'
}
function draw(){
 const singles=db.series[mode],isAsset=view==='asset',rows=isAsset?singles[symbol]:db[view],r=rows[0];
 const views={asset:'按品种',oil:'两种原油合计',common:'四合约共同区间'};
 $('modes').innerHTML=Object.entries({available:'主表 · 280 根预热',prior:'对照 · 744 根预热',common:'共同区间'}).map(([k,v])=>control(v,k,'mode',mode)).join('');
 $('views').innerHTML=Object.entries(views).map(([k,v])=>control(v,k,'view',view)).join('');
 $('cards').innerHTML=syms.map(s=>{
  const list=singles[s],t=list[0];
  return '<button class="card" data-symbol="'+s+'" aria-pressed="'+(isAsset&&symbol===s)+'"><span class="line"><strong>'+names[s]+'</strong><small>'+s+'</small></span><span class="line spaced"><span class="money '+color(t.net)+'">'+money(t.net)+'</span>'+spark(t)+'</span><small>USDT · '+t.start.slice(0,10)+' 起</small><div class="params">'+t.name+'</div><span class="line end"><span>胜率 '+pct(t.rate)+'</span><span class="muted">盈利 '+count(list)+' / 28</span></span></button>';
 }).join('');
 $('title').textContent=(isAsset?names[symbol]+' · '+symbol:views[view])+'  ｜  28 组参数';
 $('range').textContent=r.start+' 至 '+r.end+'  ·  '+r.bars.toLocaleString('en-US')+' 根小时 K 线  ·  初始资金 '+(isAsset?'10,000':view==='oil'?'20,000':'40,000')+' USDT';
 const wr=Math.max(...rows.map(x=>x.rate)),best=rows.filter(t=>t.rate===wr),badge=isAsset&&r.risk?'<span class="warning">该组有 '+r.risk+' 笔止损距离 ≥ 10%</span>':'';
 const name=t=>isAsset?link(t.review,t.name):'<b>'+t.name+'</b>';
 $('note').innerHTML='净盈亏最高　'+name(r)+'　'+amount(r.net)+badge+'　　 净胜率最高　'+best.map(t=>name(t)+'　'+pct(t.rate)+'（'+amount(t.net)+'）').join('、');
 $('download').href=isAsset?({available:'all-cases',prior:'prior-cases',common:'common-cases'}[mode]+'.csv'):view==='oil'?'oil.csv':'ranking.csv';
 $('download').textContent=isAsset?'4 品种参数 CSV ↓':'组合参数 CSV ↓';
 $('guide').textContent=isAsset?'点击参数或「K 线」打开逐笔复盘。连赢、连亏取连续平仓的最长记录。止损 ≥10% 为风险提示，10 倍逐仓有提前强平的可能。':'点击各品种的净盈亏查看对应 K 线与交易。各账户独立计算，本表只对相同区间和相同参数求和。';
 const common=[['name','周期 / 橙 / 蓝'],['net','期末净盈亏'],['rate','净胜率'],['closed','平仓'],['wins','赢 / 亏'],['roi','收益率'],['dd','最大回撤']];
 const cols=isAsset?[...common,['wstreak','连赢'],['lstreak','连亏'],['settled','平仓净额'],['fees','手续费'],['opened','在仓'],['risk','止损 ≥10%'],['links','逐笔明细']]:[...common,...Object.keys(r.parts).map(s=>[s,names[s]]),['opened','在仓'],['pos','盈利品种']];
 const sorted=rows.filter(t=>(!$('length').value||t.period===+$('length').value)&&(!$('multiple').value||t.inner===+$('multiple').value)&&(!$('result').value||color(t.net)===$('result').value));
 function value(t,k){return k==='name'?t.period*10+t.inner:t.parts&&k in t.parts?t.parts[k]:t[k]}
 sorted.sort((a,b)=>(value(a,order)-value(b,order))*(desc?-1:1)||b.net-a.net);
 $('count').textContent=sorted.length+' / 28 组';
 $('head').innerHTML='<tr>'+cols.map(([key,label])=>key==='links'?'<th>'+label+'</th>':'<th aria-sort="'+(order===key?(desc?'descending':'ascending'):'none')+'"><button data-sort="'+key+'">'+label+(order===key?(desc?' ↓':' ↑'):'')+'</button></th>').join('')+'</tr>';
 function cell(t,key,i){
  if(key==='name')return '<span class="idx">'+(i+1)+'</span>'+name(t);
  if(key==='net'||key==='settled')return amount(t[key]);
  if(key==='wins')return t.wins+' / '+t.losses;
  if(key==='fees')return t.fees.toFixed(2);
  if(['rate','roi','dd'].includes(key))return pct(t[key]);
  if(key==='risk')return t.risk?'<span class="tag">'+t.risk+' 笔</span>':'—';
  if(key==='links')return link(t.review,'K 线')+link(t.review+'#account-equity','资金')+'<a href="'+t.csv+'" download>CSV</a>';
  if(t.parts&&key in t.parts)return link(singles[key].find(a=>a.case===t.case).review,amount(t.parts[key]));
  return t[key];
 }
 $('rows').innerHTML=sorted.map((t,i)=>'<tr data-case="'+t.case+'">'+cols.map(([key])=>'<td class="'+(syms.includes(key)?'val':'')+'">'+cell(t,key,i)+'</td>').join('')+'</tr>').join('')||'<tr><td colspan="'+cols.length+'">没有符合条件的组合，请调整筛选条件。</td></tr>';
 document.querySelector('.table').scrollTop=0;
}
function reset(){order='net';desc=true;for(const el of document.querySelectorAll('select'))el.value='';draw()}
$('filters').onchange=draw;$('reset').onclick=reset;
$('modes').onclick=e=>{if(e.target.dataset.mode){mode=e.target.dataset.mode;view='asset';reset()}};
$('views').onclick=e=>{if(e.target.dataset.view){view=e.target.dataset.view;if(view!=='asset')mode=view==='oil'?'available':'common';reset()}};
$('cards').onclick=e=>{const t=e.target.closest('button');if(t){symbol=t.dataset.symbol;view='asset';reset()}};
$('head').onclick=e=>{const k=e.target.dataset.sort;if(k){desc=k===order?!desc:!['name','dd','risk','lstreak'].includes(k);order=k;draw()}};
draw();
</script></body></html>"""
(HERE / "comparison.html").write_text(
    template.replace("__DATA__", json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
)
