"""Offline explorer for the original screen, controls and cap sensitivity."""

import json
from publish import OUT, rows, cases, byid, enrich, keys

HTML = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>ETHUSDT · 高斯突破与加码</title>
<style>
:root{color-scheme:light dark;--bg:#f4f7fa;--fg:#132a41;--dim:#4d6479;--paper:#fff;--line:#dce4ed;--p:#00745b;--n:#c03547;--blue:#1c59b3;--tint:#e5f0ff}
@media(prefers-color-scheme:dark){:root{--bg:#101722;--fg:#eef4fd;--dim:#afc1d6;--paper:#182435;--line:#33465a;--p:#58ddbb;--n:#ff98a3;--blue:#9dc6ff;--tint:#223c5c}}
*{box-sizing:border-box}body{background:var(--bg);color:var(--fg);margin:0;font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;font-variant-numeric:tabular-nums}main{max-width:1490px;margin:auto;padding:28px 32px}h1,h2,h3,p{margin:0}h1{font-size:28px;letter-spacing:-.03em}h2{font-size:19px}h3{font-size:17px}.row,nav,.opts{display:flex;flex-wrap:wrap;align-items:center;gap:10px}.row{justify-content:space-between}.sec{margin:22px 0 10px}a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}small,p,label,footer{color:var(--dim);font-size:13px}nav a,select,button{font:inherit;cursor:pointer;background:var(--paper);color:var(--fg);border-radius:7px;border:1px solid var(--line);padding:6px 11px}nav a:first-child,button.on{background:#235bbb;color:white;border-color:#235bbb}select{margin-left:4px}button:hover,select:hover{border-color:var(--blue)}.panel,.scroll,article{background:var(--paper);border:1px solid var(--line);border-radius:12px}.panel,article{padding:16px 19px}.cards{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:13px}.big{font-size:25px}.pos{color:var(--p)}.neg{color:var(--n)}.tag{color:var(--blue);background:var(--tint);padding:3px 7px;border-radius:6px;font-size:12px}article{display:grid;gap:8px}article .row:last-child{border-top:1px solid var(--line);padding-top:9px}article svg{width:100%;height:68px}article p{min-height:42px}.scroll{overflow:auto;max-height:670px;margin-top:12px}table{border-spacing:0;white-space:nowrap;width:100%;text-align:right;font-size:13px}td,th{padding:10px 9px;border-bottom:1px solid var(--line)}th{position:sticky;top:0;z-index:2;background:var(--paper);color:var(--dim);font-weight:500}th:first-child,td:first-child{position:sticky;left:0;text-align:left;z-index:1;background:var(--paper)}th:first-child{z-index:3}tr:hover td{background:var(--tint)}th button{background:none;border:0;padding:0;color:inherit}summary{cursor:pointer;font-weight:600}#readout{margin:10px 0}.bar{display:inline-block;background:var(--p);height:7px;border-radius:4px}.dist{display:grid;grid-template-columns:repeat(3,1fr);gap:25px;margin-top:15px}.track{background:var(--line);height:7px;border-radius:4px;margin:7px 0;font-size:0;line-height:0}.note{margin-top:14px}footer{margin:19px 0}details{margin-top:13px}#pages{margin:12px 0}.tip{border-left:3px solid var(--blue);padding-left:12px}button:disabled{opacity:.5;cursor:default}
@media(max-width:890px){main{padding:16px}h1{font-size:23px}.cards,.dist{grid-template-columns:1fr;gap:10px}.panel,article{padding:13px}article p{min-height:0}}
</style>
<main><header class="row"><div><small>ETHUSDT　/　币安 U 本位永续　/　2025.12.22 — 2026.12.22</small><h1>高斯通道 × MACD 4C × CCI · 顺势突破加码</h1></div>
<nav><a href="report.html">阅读 Archify 分析 ↗</a><a href="#detail">15 组逐笔复盘</a><a href="#grid">全部参数 ↓</a></nav></header>
<section class="panel note"><div class="row"><h2>2,916 组主测试中，779 组盈利，86 组同时达到 55% 胜率</h2><small>每个级别 972 组 · 原规则不设止损距离上限</small></div>
<div class="dist" id="dist"></div></section>
<div class="row sec"><h2>优先核对的三组</h2><div class="opts"><button id="normal">主测试代表组</button><button id="bounded">补测 · 止损距离 &lt; 8%</button></div></div>
<div class="cards" id="cards"></div><p class="note tip" id="warning"></p>
<div id="detail" class="row sec"><h2>重点案例 · 交易明细与加码对照</h2><a href="shortlist.csv" download>下载 15 组对照 CSV</a></div>
<p>展开各行的 K 线可逐笔定位入场条件。净额为期末权益减本金，含未平仓浮盈亏。前 9 个月和后 3 个月各自空仓开始，分界设在北京时间 2026-09-22。</p>
<div class="scroll" style="max-height:434px"><table id="caseTable"></table></div>
<section class="row sec" id="grid"><h2>组合筛选和排序</h2><div class="opts"><a href="main.csv" download>主测试 CSV</a> · <a href="controls.csv" download>关闭部分条件的对照 CSV</a></div></section>
<div class="panel"><div class="opts" id="filters"><label>样本<select id="scope"><option value="main">主测试 2,916</option><option value="other">对照 3,996</option><option value="all">合计 6,912</option></select></label><label>止损上限<select id="cap"><option value="">不限</option><option value="cap8_">严格小于 8%</option></select></label>
<label>平仓至少<select id="count"><option value="0">不限</option><option>50</option><option>100</option><option>150</option><option>200</option></select></label>
<label>胜率至少<select id="rate"><option value="0">不限</option><option value="50">50%</option><option value="55">55%</option><option value="60">60%</option></select></label>
<label>盈亏<select id="profit"><option value="0">不限</option><option value="1">全年盈利</option><option value="2">全年及两段均盈利</option></select></label><button id="clear">重置</button></div>
<div class="opts note" id="params"></div></div>
<div class="row" id="readout"><strong id="summary"></strong><small>点击表头排序。相邻组固定图表周期及止损上限，只改一项参数一档。</small></div>
<div class="scroll" id="datawrap"><table id="table"></table></div><div class="row" id="pages"><button id="back">上一页</button><span id="page"></span><button id="next">下一页</button></div>
<details class="panel"><summary>交易规则、费用和数据限制</summary>
<p>通道倍数固定为 1.414，DIF 取 EMA12 减 EMA26，CCI 20，极值 ±200。高斯中轨同向、同向 K 线收盘在同侧轨道外且 DIF、CCI 同向增强。顺向 DI 差多单为 +DI 减 −DI，空单相反。DMI 与 ADX 均为 Wilder 14。首单止损固定在中轨，加码止损固定在同侧外轨。止损距离取参考收盘价到止损价的绝对差除以参考收盘价。</p>
<p>每笔目标保证金 400 USDT，10 倍杠杆，独立本金 10,000 USDT，单边费率 0.05%，进场和止损计 2 bp 不利滑点，按币安历史结算资金费。平仓后最多再进场三次，同一时间只持一笔。回撤按收盘标记价权益计算。15 分钟原生 K 线合成 30 分钟和 1 小时，同根双触发用 1 分钟成交价核对。</p>
<p>不限制止损距离时，部分止损可能晚于实盘强平。上限测试按信号过滤并重新回放，不改变止损价格。选参和比较使用同一段数据，未模拟交易所强平、排队和网络延迟。CSV 中停用的阈值以“关闭”显示。各段独立计算，不可直接加总。</p></details>
<footer><a href="../../15m/results/review/review.html">原始 15 分钟策略复盘</a>　·　<a href="report.html">参数贡献与风险分析</a>　·　<a href="shortlist.csv">重点组合账单汇总</a></footer>
</main>
<script>
const $=id=>document.getElementById(id), data=__ROWS__, samples=__SAMPLES__;
const fmt=n=>n.toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2}),pc=n=>fmt(n)+'%', cash=n=>'<b class="'+(n>0?'pos':'neg')+'">'+(n>0?'+':'')+fmt(n)+'</b>';
const link=(name,label,path='review.html')=>'<a target="_blank" rel="noopener" href="cases/'+name+'/results/review/'+path+'">'+label+'</a>';
const line=r=>r.interval+' · '+r.period+' / '+r.poles+' 极 · '+r.rr+'R';
const rule=r=>(r.di?'DI ≥ '+r.di:'DI 不限')+'　'+(r.adx?'ADX &gt; '+r.adx:'ADX 不限')+'　止损 ≥ '+r.stop+'%';
$('dist').innerHTML=['15m','30m','1h'].map((x,j)=>{let n=[322,343,114][j];return '<div><div class="row"><b>'+['15 分钟','30 分钟','1 小时'][j]+'</b><small>'+n+' 组盈利 · '+pc(n/9.72)+'</small></div><div class="track"><i class="bar" style="width:'+n/9.72+'%"></i></div></div>'}).join('');
function curve(v){
 let low=Math.min(...v),hi=Math.max(...v),y=n=>65-60*(n-low)/(hi-low||1);
 const pts=v.map((a,i)=>(i*400/(v.length-1)).toFixed(1)+','+y(a).toFixed(1)).join(' ');
 return '<svg viewBox="0 0 400 70" preserveAspectRatio="none" role="img" aria-label="每日累计盈亏"><path stroke="var(--dim)" stroke-dasharray="4 4" opacity=".7" d="M0 '+y(0)+'H400 M300 0V70"/><polygon points="0,'+y(0)+' '+pts+' 400,'+y(0)+'" fill="var(--p)" opacity=".08"/><polyline points="'+pts+'" fill="none" stroke="var(--p)" stroke-width="1.7"/></svg>'
}
function display(cap){
 $('normal').classList.toggle('on',!cap);$('bounded').classList.toggle('on',cap);
 const picks=cap?[7,8,10]:[0,1,2], comments=cap?['加码后多赚 608.02，最长连亏 5 笔。已平多单合计亏 99.29，收益主要来自空单。','相邻 9 组均盈利。加码后多赚 1,074.15，回撤高于不设上限版本的 8.85%。','8% 补测胜率最高。后 3 个月贡献较多，已平多单合计亏 300.62。']:['主测试盈利组中胜率最高。两笔计划止损距离达到 10%，需留意强平风险。','前后两段都盈利。取消 ADX 过滤后，全年净额增加 279.12。','主测试净额最高。前 9 个月表现领先，最后 3 个月独立复测转亏。'];
 $('cards').innerHTML=picks.map((j,i)=>{let r=samples[j];return '<article><div class="row"><h3>'+line(r)+'</h3><span class="tag">'+(cap?'距离 &lt; 8%':'不限上界')+'</span></div><small>'+rule(r)+'</small><div class="row"><span class="big">'+cash(r.net)+'</span><b>'+pc(r.rate)+' 胜率</b></div><div class="row"><small>平仓 '+r.n+' 笔</small><small>回撤 '+pc(r.dd)+'</small><small>后 3 个月 '+cash(r.test_net)+'</small></div>'+curve(r.curve)+'<p>'+comments[i]+'</p><div class="row">'+link(r.uid,'逐笔 K 线 ↗')+link(r.uid,'账户资金','review.html#account-equity')+link(r.uid,'账单 CSV','trade-ledger.csv')+'</div></article>'}).join('');
 $('warning').textContent='折线为每日累计净盈亏，单位 USDT，竖虚线为时间分界。'+(cap?'止损上限是看完主测试后追加的研究条件。超过或达到 8% 时跳过信号，继续等待下一根满足条件的 K 线。':'主测试只设止损下限。按前九个月平仓至少 60 笔、胜率至少 50% 且盈利排序，前五名在后三个月均亏损。')
}
$('normal').onclick=()=>display(false);$('bounded').onclick=()=>display(true);display(true);
const head=['K 线 / 周期 / 极点 / 目标','DI ≥','ADX &gt;','止损距离','平仓','胜率','期末净额','最大回撤','前 9 月','后 3 月','加码增量','连赢 / 亏','逐笔复盘'];
$('caseTable').innerHTML='<thead><tr>'+head.map(t=>'<th>'+t+'</th>').join('')+'</tr></thead><tbody>'+[7,8,10,9,11,0,1,2,3,4,5,6,12,13,14].map(j=>{let r=samples[j];return '<tr>'+[link(r.uid,line(r)),r.di||'—',r.adx||'—',r.stop+'% ≤ d'+(r.cap?' &lt; 8%':''),r.n,pc(r.rate),cash(r.net),pc(r.dd),cash(r.train_net),cash(r.test_net),cash(r.increment),r.mw+' / '+r.ml,link(r.uid,'K 线')+' · '+link(r.uid,'加码账单','trade-ledger.csv')+' · '+link(r.uid,'仅首单','trade-ledger-base.csv')].map(v=>'<td>'+v+'</td>').join('')+'</tr>'}).join('')+'</tbody>';
const specs={interval:'图表',period:'高斯周期',poles:'极点',rr:'目标 R',di:'顺向 DI ≥',adx:'ADX >',stop:'止损下限 %'};
for(const [k,title] of Object.entries(specs)){
 const el=document.createElement('label');el.textContent=title;const s=document.createElement('select');s.id='f_'+k;s.add(new Option('全部',''));
 for(const v of [...new Set(data.map(r=>r[k]))].sort((a,b)=>a-b))s.add(new Option(v||'关闭',v));el.append(s);$('params').append(el)
}
let page=0,order=-1,sort='net',pool=[],prefix='',size=60;
function refresh(){
 prefix=$('cap').value;
 const mode=$('scope').value,cond=Object.keys(specs).map(k=>[k,$('f_'+k).value]).filter(([k,v])=>v!=='');
 pool=data.filter(r=>(mode==='all'||r.main===(mode==='main'))&&cond.every(([k,v])=>String(r[k])===v)&&r[prefix+'n']>=+$('count').value&&r[prefix+'rate']>=+$('rate').value&&($('profit').value==='0'||r[prefix+'net']>0&&($('profit').value==='1'||r[prefix+'train_net']>0&&r[prefix+'test_net']>0)));
 pool.sort((a,b)=>order*(a[prefix+sort]-b[prefix+sort])||b[prefix+'net']-a[prefix+'net']);page=0;draw()
}
function draw(){
 let cols=[['','图表 · 高斯周期 / 极点 · R'],['','DI ≥'],['','ADX &gt;'],['','止损 ≥'],['n','平仓'],['rate','胜率'],['net','净额'],['dd','回撤'],['train_net','前 9 月'],['test_net','后 3 月'],['base_net','仅首单'],['increment','加码增量'],['','相邻盈利'],['','上限 7% 净额'],['','上限 9% 净额']];
 $('summary').textContent='匹配 '+pool.length+' 组　·　盈利 '+pool.filter(r=>r[prefix+'net']>0).length+' 组　·　'+(prefix?'止损距离 < 8%':'不设止损上限');
 $('table').innerHTML='<thead><tr>'+cols.map(([k,t])=>'<th>'+(k?'<button data-sort="'+k+'">'+t+(sort===k?(order===1?' ↑':' ↓'):'')+'</button>':t)+'</th>').join('')+'</tr></thead><tbody>'+pool.slice(page*size,(page+1)*size).map(r=>{let z=k=>r[prefix+k],u=z('review');return '<tr>'+[u?link(u,line(r)+' ↗'):line(r),r.di||'—',r.adx||'—',r.stop?r.stop+'%':'—',z('n'),pc(z('rate')),cash(z('net')),pc(z('dd')),cash(z('train_net')),cash(z('test_net')),cash(z('base_net')),cash(z('increment')),r.adjacent?z('near')+' / '+r.adjacent:'—',cash(r.cap7_net),cash(r.cap9_net)].map(v=>'<td>'+v+'</td>').join('')+'</tr>'}).join('')+'</tbody>';
 for(let b of $('table').querySelectorAll('button'))b.onclick=()=>{let k=b.dataset.sort;order=k===sort?-order:k==='dd'?1:-1;sort=k;refresh()};
 $('page').textContent=pool.length?'第 '+(page+1)+' / '+Math.ceil(pool.length/size)+' 页':'没有满足条件的组合';$('datawrap').scrollTop=0;
 $('back').disabled=page===0;$('next').disabled=(page+1)*size>=pool.length
}
$('params').onchange=$('filters').onchange=refresh;
$('clear').onclick=()=>{document.querySelectorAll('select').forEach(s=>s.selectedIndex=0);order=-1;sort='net';refresh()};
$('back').onclick=()=>{page--;draw()};$('next').onclick=()=>{page++;draw()};refresh()
</script></html>"""


def build():
    enrich()
    data = []
    for r in rows:
        cols = keys + ["main", "adjacent", "cap7_net", "cap9_net"]
        for p in ["", "cap8_"]:
            cols += [
                p + k for k in "review n net rate dd train_net test_net base_net increment near mw ml".split()
            ]
        data.append({k: round(r[k], 6) if isinstance(r[k], float) else r[k] for k in cols if k in r})
    samples = []
    for t in cases:
        row = byid[t["source"]]
        p = "cap8_" if t["cap"] else ""
        cfg = {k: row[k] for k in keys}
        cfg.update({k: row[p + k] for k in "n net rate dd train_net test_net increment mw ml".split()})
        eq = json.loads((OUT / "cases" / t["id"] / "results/result.json").read_text())["equity"]
        curve = [round(z["equity"] - 10000, 2) for z in eq[:: (len(eq) - 1) // 365]]
        assert len(curve) == 366
        samples.append(dict(cfg, cap=t["cap"], uid=t["id"], curve=curve))
    (OUT / "index.html").write_text(
        HTML.replace("__ROWS__", json.dumps(data, separators=(",", ":"))).replace(
            "__SAMPLES__", json.dumps(samples)
        )
    )


if __name__ == "__main__":
    build()
