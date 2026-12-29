"""Build the offline comparison page. Workflow: grid.py, sensitivity.py, charts.py (also --extra), analysis_grid.py, publish.py, index.py."""

import json
from grid import ROOT, read

TEMPLATE = """<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>双肯特纳逆势 · 商品永续 420 组对照</title>
<style>
:root{color-scheme:light dark;--bg:#f4f6f9;--paper:#fff;--ink:#142c40;--dim:#51687b;--line:#dce3ec;--blue:#235ab8;--p:#00684f;--n:#b33243;--light:#edf5ff;--gain:22 168 130;--loss:224 77 90}
@media(prefers-color-scheme:dark){:root{--bg:#10161f;--paper:#182330;--ink:#f1f5f9;--dim:#aebdd2;--line:#334458;--blue:#9cc3ff;--p:#62e4c2;--n:#ff98a4;--light:#20344e;--gain:22 151 121;--loss:209 61 81}}
*{box-sizing:border-box}body{background:var(--bg);color:var(--ink);font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;font-variant-numeric:tabular-nums;margin:0}main{max-width:1450px;margin:auto;padding:28px 38px 55px}
h1,h2,h3,p{margin:0}h1{font-size:29px;letter-spacing:-.04em}h2{font-size:19px}h3{font-size:17px}small,p,footer,label{color:var(--dim);font-size:13px}header,.row,nav,.filters{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
nav,.filters{justify-content:flex-start}a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}button,select,nav a{cursor:pointer;font:inherit;color:var(--ink);background:var(--paper);padding:6px 10px;border-radius:7px;border:1px solid var(--line)}
button:hover,nav a:hover{border-color:var(--blue);text-decoration:none}nav a:first-child,button[aria-pressed=true]{color:white;background:#235ab8;border-color:#235ab8}
.section{margin:23px 0 11px}.grid{display:grid;gap:14px;grid-template-columns:repeat(3,minmax(0,1fr))}.panel,.wrap{background:var(--paper);border:1px solid var(--line);border-radius:13px}.panel{padding:16px 19px}article{display:flex;flex-direction:column;gap:7px}article svg{width:100%;height:76px}article p{min-height:42px}article .row:last-child{padding-top:7px;border-top:1px solid var(--line)}
.amount{font-size:24px}.pos{color:var(--p)}.neg{color:var(--n)}.muted{color:var(--dim)}.badge{font-size:12px;padding:2px 7px;background:var(--light);color:var(--blue);border-radius:5px}.hero{margin:16px 0;display:flex;align-items:center;gap:14px;flex-wrap:wrap}
.hero b{font-size:17px}.meter{display:flex;width:min(32%,380px);height:10px;border-radius:7px;overflow:hidden}select{font-size:13px;margin-left:4px}#map{overflow-x:auto;margin:10px 0 4px}#map table{table-layout:fixed;min-width:685px;border-spacing:4px}#map td{padding:0}#map a{display:block;color:var(--ink);border-radius:5px;padding:5px 8px}#map a:hover{outline:2px solid var(--blue);text-decoration:none}#map th,#map td{text-align:center}#map th{font-weight:500;font-size:13px;color:var(--dim)}#map .chosen{box-shadow:inset 0 0 0 2px var(--blue)}
table{width:100%;white-space:nowrap}.wrap{overflow:auto;max-height:75vh;margin:12px 0}.list{border-spacing:0;text-align:right;font-size:13px}.list th,.list td{padding:10px 9px;border-bottom:1px solid var(--line)}.list th{color:var(--dim);font-weight:500;position:sticky;top:0;background:var(--paper);z-index:2}.list td:first-child,.list th:first-child{position:sticky;left:0;background:var(--paper);text-align:left;z-index:1}.list th:first-child{z-index:3}.list tbody tr:hover,.list .picked td{background:var(--light)}.list button{padding:0;border:0;color:inherit}#filters{gap:9px}.list tr:hover td:first-child{background:var(--light)}.twocol{display:grid;grid-template-columns:1fr 1fr;gap:14px}.twocol p{line-height:1.85}.actions{display:flex;gap:7px;flex-wrap:wrap}footer{line-height:1.9;margin-top:16px}#found{margin-top:11px}#method{margin-top:14px}summary{cursor:pointer;font-weight:600}details p{margin:6px 0}
@media(max-width:900px){.grid,.twocol{grid-template-columns:1fr}main{padding:17px}h1{font-size:24px}.meter{width:100%}article p{min-height:0}.panel{padding:14px}.filters{gap:8px}article svg{height:65px}}
</style>
<main>
<header><div><small>商品永续　/　1 小时　/　截至 2026-12-23 08:00 北京时间</small>
<h1>双肯特纳逆势 · DI 与 ADX 的 420 组对照</h1></div>
<nav><a href="report.html">阅读 Archify 分析 ↗</a><a href="#list">参数与逐笔交易 ↓</a><a href="trades-all.csv" download>全部交易 CSV</a></nav></header>
<div class="hero panel"><b>加入 ADX 后</b><div class="meter"><i style="width:20.833%;background:#139e81"></i><i style="width:10.278%;background:#9aa7b8"></i><i style="flex:1;background:#de6274"></i></div>
<span class="pos">75 组改善</span><span class="muted">37 组不变</span><span class="neg">248 组降低</span><small>360 组分别与相同通道、相同 DI 的 60 组对照比较。</small></div>
<div class="row section"><h2>优先研究的三组 · 通道均为 40 / 3 / 4</h2><small>折线为累计净盈亏，竖虚线标出各自时间中点。金额单位为 USDT。</small></div>
<div class="grid" id="cards"></div>
<div class="row section"><h2>换一档参数，结果怎么变？</h2>
<div class="filters"><label>品种<select id="market"></select></label><label>通道<select id="band"></select></label><label>指标<select id="metric"><option value="net">期末净额</option><option value="da">较仅 DI 增量</option><option value="rate">净胜率</option><option value="dd">最大回撤</option><option value="closed">平仓笔数</option><option value="last">后半段净额</option></select></label></div></div>
<section class="panel"><div class="row"><strong id="caption"></strong><small>单击数值查看逐笔 K 线，蓝框为五组候选。悬停可查交易笔数。</small></div><div id="map"></div><p id="detail"></p></section>
<div class="row section" id="list"><h2>逐组复盘</h2><div class="actions" id="tabs"><button data-tab="main">主测试 420</button><button data-tab="picks">研究候选 5</button><button data-tab="extra">上下调 1 点 20</button><button data-tab="base">无过滤原版 12</button></div></div>
<div class="filters" id="filters"><label>品种<select id="symbol"></select></label><label>通道<select id="channel"></select></label><label>反向 DI ≤<select id="di"></select></label><label>ADX &lt;<select id="adx"></select></label>
<label>至少平仓<select id="minimum"><option value="0">不限</option><option>10</option><option>15</option><option>20</option><option>30</option><option>50</option><option>100</option></select></label>
<label>筛选<select id="test"><option value="all">全部结果</option><option value="pos">盈利</option><option value="neg">亏损</option><option value="zero">无交易</option><option value="safe">去最大两赢仍盈利</option><option value="twin">前后半段均盈利</option><option value="better">盈利且超过两对照</option></select></label><button id="reset">重置</button></div>
<div class="row" id="found"><small id="count" aria-live="polite"></small><a id="download" download></a></div>
<div class="wrap"><table class="list"><thead id="head"></thead><tbody id="rows"></tbody></table></div>
<p>点击表头排序。较原版、较仅 DI 两列的金额可以点开对应对照。期末净额包含浮动盈亏，胜率仅统计已平仓交易。相邻盈利数仅统计主测试内单独变动 5 点的数值档。</p>
<details class="panel" id="method"><summary>如何筛选，以及哪些风险会影响结果？</summary>
<p>原版按各品种 28 组的期末净额选前三，分别测试 5 档反向 DI 和 7 档 ADX，共 420 组。其中 174 组盈利，5 组无交易。24 组同时盈利并超过原版和仅 DI 版本。要求至少 15 笔平仓、减去最大两笔盈利后仍盈利、相邻 5 点各组全盈利、所有计划止损距离都小于 10%，剩下 5 组。优先展示后半段表现最好的 3 组。</p>
<p>黄金从 2025-12-23 08:00 开始，白银从 2026-01-19 10:00 开始，两种原油从 2026-04-13 09:00 开始。各取 280 根预热，不纳入盈亏。按各自正式小时数平分前后两段，净额按权益差。跨品种的时长不同，无法直接视为同期限的表现。</p>
<p>币安永续每组初始 10,000 USDT，每笔保证金 400 USDT，10 倍杠杆，单边 0.05% 手续费，扣费前盈亏比 1∶1。按每小时收盘计算回撤。未计资金费、额外滑点及强平。实际可能在止损成交前触发强平。</p>
<p>多单 DI 差取 +DI 减 −DI，空单反向，要求差值 ≥ 负上限。ADX14 须严格低于所选上限，均按 Wilder 14 周期。所有参数筛选与敏感性检查使用同一段行情，尚需新数据验证。</p></details>
<footer><a href="../comparison.html">返回四品种原始 28 组</a>　·　<a href="summary.csv" download>主测试 CSV</a>　·　<a href="sensitivity.csv" download>单点补测 CSV</a>　·　<a href="baselines.csv" download>原版 CSV</a>　·　<a href="trades-all.csv" download>主测试全部 22,245 条开仓记录</a></footer>
</main><script>
const data=__DATA__, $=id=>document.getElementById(id), all=data.main;
const fmt=n=>n==null?'—':n.toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
const sig=n=>n==null?'—':(n>0?'+':'')+fmt(n),pct=n=>n==null?'—':fmt(n)+'%';
const cash=n=>'<b class="'+(n>0?'pos':n<0?'neg':'')+'">'+sig(n)+'</b>';
const link=(url,text)=>'<a target="_blank" rel="noopener" href="'+url+'">'+text+'</a>';
const notes=['前后两段都盈利。四组单点补测也都通过这一检查。只有 16 笔，仍需积累新样本。','同 DI 对照只减少 1 笔亏损单。将 DI 改为 14 或 16，仍有盈利，收益集中在前半段。','主测试净额最高。若将 ADX 上限从 55 收紧到 50，净额降至 +124.66。'];
function spark(r){
 const v=[0,...r.curve],hi=Math.max(...v),lo=Math.min(...v),y=x=>71-66*(x-lo)/(hi-lo||1);
 const pts=v.map((x,i)=>(400*i/(v.length-1)).toFixed(1)+','+y(x).toFixed(1)).join(' ');
 return '<svg viewBox="0 0 400 76" preserveAspectRatio="none" role="img" aria-label="累计净盈亏"><path stroke="var(--dim)" stroke-dasharray="4 4" opacity=".52" d="M0 '+y(0)+'H400 M200 0V76"/><polygon points="0,'+y(0)+' '+pts+' 400,'+y(0)+'" fill="var(--p)" opacity=".07"/><polyline points="'+pts+'" fill="none" stroke="var(--p)" stroke-width="1.7"/></svg>'
}
$('cards').innerHTML=data.picks.slice(0,3).map((r,i)=>'<article class="panel"><div class="row"><h3>'+r.asset+' · DI ≤ '+r.di+' · ADX &lt; '+r.adx+'</h3><span class="badge">'+['优先观察','区间对照','收益最高'][i]+'</span></div><div class="row"><span class="amount">'+cash(r.net)+'</span><small>较仅 DI '+cash(r.da)+'</small></div><div class="row"><span>'+r.closed+' 笔 · '+pct(r.rate)+' 胜率</span><span>回撤 '+pct(r.dd)+'</span></div>'+spark(r)+'<div class="row"><small>前半 '+cash(r.first)+'</small><small>后半 '+cash(r.last)+'</small></div><p>'+notes[i]+'</p><div class="row">'+link(r.review,'逐笔 K 线 ↗')+link(r.review+'#account-equity','账户资金')+'<button data-map="'+i+'">相邻参数 ↓</button></div></article>').join('');
function options(id,values,any=true){
 const el=$(id),prev=el.value;
 el.replaceChildren();if(any)el.add(new Option('全部',''));
 for(const [k,v] of values)el.add(new Option(v,k));
 if([...el.options].some(x=>x.value===prev))el.value=prev;
}
const symbols=rows=>new Map(rows.map(r=>[r.symbol,r.asset]));
const bands=rows=>new Map(rows.map(r=>[r.case,r.channel]));
function detail(r){return r.asset+' '+r.channel+' · DI ≤ '+r.di+' · ADX '+(r.adx?'&lt; '+r.adx:'不限')+'　'+r.closed+' 笔平仓　净额 '+cash(r.net)+'　胜率 '+pct(r.rate)+'　回撤 '+pct(r.dd)+'　去最大两赢 '+cash(r.ex2)}
function heat(){
 const rows=all.filter(r=>r.symbol===$('market').value);
 options('band',bands(rows),false);
 const arr=rows.filter(r=>r.case===$('band').value),metric=$('metric').value,cols=[30,35,40,45,50,55,null];
 const w=r=>metric==='rate'?(r.rate??50)-50:r[metric],max=Math.max(1,...arr.map(r=>Math.abs(w(r))));
 $('caption').innerHTML=arr[0].symbol+'　'+arr[0].channel+'　'+link(arr[0].baseline,'原版 '+sig(arr[0].original)+' ↗');
 let html='<table><thead><tr><th>反向 DI</th>'+cols.map(a=>'<th>'+(a?'ADX &lt; '+a:'ADX 不限')+'</th>').join('')+'</tr></thead><tbody>';
 for(const d of [10,15,20,25,30]){
 html+='<tr><th>≤ '+d+'</th>';
 for(const a of cols){
 const r=arr.find(r=>r.di===d&&r.adx===a),v=r[metric],num=w(r),fill=(metric==='dd'?'loss':num>=0?'gain':'loss'),alpha=.04+.29*Math.abs(num)/max;
 const str=metric==='closed'?v:metric==='rate'||metric==='dd'?pct(v):sig(v);
 html+='<td><a data-id="'+r.id+'" class="'+(r.pick?'chosen':'')+'" style="background:rgb(var(--'+fill+') / '+alpha+')" target="_blank" rel="noopener" href="'+r.review+'">'+str+'</a></td>'
 }html+='</tr>'}
 $('map').innerHTML=html+'</tbody></table>';
 $('detail').innerHTML=detail(arr.reduce((x,y)=>x.net>y.net?x:y));
 for(let cell of $('map').querySelectorAll('a')){
 const r=arr.find(x=>x.id===cell.dataset.id);
 cell.onfocus=cell.onmouseenter=()=>{$('detail').innerHTML=detail(r)}
 }
}
options('market',symbols(all),false);$('market').value='BZUSDT';heat();
for(let id of ['market','metric','band'])$(id).onchange=heat;
for(let b of document.querySelectorAll('[data-map]'))b.onclick=()=>{let r=data.picks[b.dataset.map];$('market').value=r.symbol;$('metric').value='net';heat();$('band').value=r.case;heat();$('map').closest('section').scrollIntoView({block:'center'});$('detail').innerHTML=detail(r)};
let tab='main',sort='net',order=-1;
const access={main:['summary.csv','420 组'],picks:['picks.csv','候选 5 组'],base:['baselines.csv','原版 12 组'],extra:['sensitivity.csv','补测 20 组']};
function reset(t){
 tab=t;sort='net';order=-1;
 const rows=data[tab];for(let b of $('tabs').children)b.setAttribute('aria-pressed',b.dataset.tab===tab);
 for(let s of $('filters').querySelectorAll('select'))s.selectedIndex=0;
 options('symbol',symbols(rows));options('channel',bands(rows));
 for(let key of ['di','adx']){
 const vals=[...new Set(rows.map(r=>r[key]))].sort((a,b)=>(a??100)-(b??100));
 options(key,vals.map(v=>[v??'off',v??'不限']));$(key).disabled=t==='base'
 }
 $('test').lastElementChild.disabled=['extra','base'].includes(tab);
 $('download').href=access[t][0];$('download').textContent='下载'+access[t][1]+' CSV';render()
}
function render(){
 let rows=data[tab].filter(r=>['symbol','channel','di','adx'].every(k=>!$(k).value||$(k).value===String(r[k==='channel'?'case':k]??'off'))&&r.closed>=+$('minimum').value&&({all:true,pos:r.net>0,neg:r.net<0,zero:r.closed+r.opened===0,safe:r.ex2>0,twin:r.first>0&&r.last>0,better:r.better}[$('test').value]));
 rows.sort((a,b)=>a[sort]==null?(b[sort]==null?0:1):b[sort]==null?-1:(typeof a[sort]==='string'?a[sort].localeCompare(b[sort]):a[sort]-b[sort])*order);
 $('count').textContent='显示 '+rows.length+' / '+data[tab].length+' 组　盈利 '+rows.filter(r=>r.net>0).length+' 组　无交易 '+rows.filter(r=>!r.closed&&!r.opened).length+' 组';
 const columns=[
 ['asset','品种 / 周期 / 橙 / 蓝',r=>link(r.review,r.asset+' · '+r.channel)],
 ['di','DI ≤',r=>r.di??'—'],['adx','ADX &lt;',r=>r.adx??'不限'],
 ['closed','平仓'],['wins','赢 / 亏',r=>r.wins+' / '+r.losses],['rate','胜率',r=>pct(r.rate)],['net','期末净额',r=>cash(r.net)],['dd','最大回撤',r=>pct(r.dd)],
 ['review','复盘',r=>link(r.review,'K 线')+' · '+link(r.review+'#account-equity','资金')+' · <a href="'+r.ledger+'" download>CSV</a>']];
 if(tab==='extra')columns.push(['center','原 DI / ADX',r=>{let p=data.picks.find(x=>x.id===r.center);return link(p.review,p.di+' / '+p.adx)}],['offset','较中心',r=>cash(r.offset)]);
 if(tab!=='base')columns.push(['db','较原版',r=>link(r.baseline,cash(r.db))]);
 if(['picks','main'].includes(tab))columns.push(['da','较仅 DI',r=>r.adx?link(r.di_review,cash(r.da)):'—'],['positive','相邻盈利',r=>r.positive+' / '+r.neighbors]);
 columns.push(['opened','在仓'],['settled','已平净额',r=>cash(r.settled)],['last','后半段',r=>cash(r.last)],['ex2','去最大两赢',r=>cash(r.ex2)],['wstreak','连赢 / 亏',r=>r.wstreak+' / '+r.lstreak],['wide','止损 ≥ 10%'],['stress3','加收 3bp/边',r=>cash(r.stress3)]);
 $('head').innerHTML='<tr>'+columns.map(([k,h])=>'<th>'+(k==='review'?h:'<button data-key="'+k+'">'+h+(k===sort?(order===1?' ↑':' ↓'):'')+'</button>')+'</th>').join('')+'</tr>';
 $('rows').innerHTML=rows.map(r=>'<tr class="'+(r.pick?'picked':'')+'">'+columns.map(([k,h,f])=>'<td>'+(f?f(r):r[k])+'</td>').join('')+'</tr>').join('')||'<tr><td colspan="'+columns.length+'">当前筛选没有匹配的组合，可重置条件。</td></tr>';
 for(let b of $('head').querySelectorAll('button'))b.onclick=()=>{let k=b.dataset.key;order=k===sort?-order:['dd','di','adx','asset','wide'].includes(k)?1:-1;sort=k;render()};
 $('rows').closest('.wrap').scrollTop=0;
}
$('filters').onchange=e=>{if(e.target.id==='symbol'){const sel=$('symbol').value;options('channel',bands(data[tab].filter(x=>!sel||x.symbol===sel)));$('channel').value=''}render()};
$('reset').onclick=()=>reset(tab);
for(const b of $('tabs').children)b.onclick=()=>reset(b.dataset.tab);
reset('main');
</script></html>
"""


if __name__ == "__main__":
    import csv
    from grid import write_csv

    obj = read(ROOT / "comparisons.json")
    with (ROOT / "summary.csv").open(encoding="utf-8-sig") as f:
        records = csv.reader(f)
        wanted = {r["id"] for r in obj["picks"]}
        rows = [next(records)] + [x for x in records if x[0] in wanted]
        assert len(rows) == 6
        write_csv("picks.csv", rows)
    for group in obj.values():
        for r in group:
            for key in ("review", "ledger", "baseline", "di_review"):
                if key in r:
                    assert (ROOT / r[key]).is_file()
    (ROOT / "index.html").write_text(
        TEMPLATE.replace(
            "__DATA__", json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        )
    )
