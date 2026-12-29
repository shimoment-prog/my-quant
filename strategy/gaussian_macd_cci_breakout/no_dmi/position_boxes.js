// Ledger timestamps use the start of each signal bar, then its close for entry.
// Keep fractional bar positions for intrabar exits resolved from 1-minute data.
function positionOf(t,index,sec,endIndex){
 const logical=stamp=>(epoch(stamp)-start)/sec;
 const exit=t[12]?t[12].split(' — '):null;
 return {
  index,trade:t,key:logical(t[5]),entry:logical(t[6]),
  exitBar:exit?Math.floor(logical(exit[0])):null,
  finish:exit?logical(exit.at(-1)):endIndex,
  entryPrice:+t[8],target:+t[9],stop:+t[10],exitPrice:exit?+t[13]:null
 };
}

function positionMarkers(positions,bars,first,last,colors){
 const list=[];
 for(const p of positions){
  const t=p.trade,long=t[2]==='多';
  if(p.key>=first&&p.key<=last)list.push({
   id:'entry-'+p.index,time:bars[p.key].time,position:long?'belowBar':'aboveBar',
   shape:long?'arrowUp':'arrowDown',color:long?colors.up:colors.dn,
   text:'#'+t[1]+' '+t[3]+' '+t[2]+'入',size:1
  });
  if(p.exitBar!==null&&p.exitBar>=first&&p.exitBar<=last)list.push({
   id:'exit-'+p.index,time:bars[p.exitBar].time,position:long?'aboveBar':'belowBar',
   shape:'circle',color:colors.muted,text:'#'+t[1]+'平',size:.7
  });
 }
 return list.sort((a,b)=>a.time-b.time);
}

// A native pane primitive follows both price and time scaling, including dragging.
function positionOverlay(chart,series,colors){
 let state=null,redraw=()=>{};
 const renderer={draw(target){
  if(!state)return;
  const {active,shown,first,bar}=state;
  const scale=chart.timeScale(),origin=scale.logicalToCoordinate(0),next=scale.logicalToCoordinate(1);
  if(origin==null||next==null||next<=origin)return;
  const step=next-origin,x=i=>origin+(i-first)*step,y=price=>series.priceToCoordinate(price);
  target.useMediaCoordinateSpace(({context:ctx,mediaSize})=>{
   const width=mediaSize.width,bottom=mediaSize.height*.60;
   ctx.save();
   ctx.beginPath();ctx.rect(0,0,width,bottom);ctx.clip();
   ctx.font='600 11px system-ui, sans-serif';ctx.lineJoin='round';
   function label(text,left,top,ink){
    const a=Math.max(3,Math.min(left,width-ctx.measureText(text).width-5));
    ctx.lineWidth=3;ctx.strokeStyle=colors.paper;ctx.strokeText(text,a,top);
    ctx.fillStyle=ink;ctx.fillText(text,a,top);
   }
   function point(a,b,ink,r){
    if(b==null)return;
    ctx.beginPath();ctx.arc(a,b,r,0,Math.PI*2);ctx.fillStyle=ink;ctx.fill();
    ctx.strokeStyle=colors.paper;ctx.lineWidth=1;ctx.stroke();
   }
   function drawBox(p){
    const a=x(p.entry),end=x(p.finish);
    if(end<0||a>width)return;
    const entry=y(p.entryPrice),target=y(p.target),stop=y(p.stop);
    if(entry==null||stop==null||target==null)return;
    const selected=p===active;
    ctx.globalAlpha=selected ? .17 : .09;
    for(const [level,ink] of [[target,colors.up],[stop,colors.dn]]){
     ctx.fillStyle=ink;
     ctx.fillRect(a,Math.min(entry,level),Math.max(2,end-a),Math.max(1,Math.abs(level-entry)));
    }
    ctx.globalAlpha=1;
    const levels=[[entry,p.entryPrice,colors.blue,'入场'],[target,p.target,colors.up,'止盈'],[stop,p.stop,colors.dn,'止损']];
    for(const [yy,price,ink,name] of levels){
     ctx.strokeStyle=ink;ctx.lineWidth=selected?1.5:1;
     ctx.setLineDash(name==='入场'?[]:[4,3]);
     ctx.beginPath();ctx.moveTo(a,yy);ctx.lineTo(end,yy);ctx.stroke();
    }
    ctx.setLineDash([]);
    if(selected){
     // Space the three captions apart even for a very narrow stop.
     let previous=0;
     levels.sort((l,r)=>l[0]-r[0]).forEach(([yy,price,ink,name],i)=>{
      const top=Math.min(bottom-4-(2-i)*15,Math.max(previous+15,yy-4));
      if(yy>=0&&yy<=bottom)label(name+' '+fmt(price),a+5,top,ink);
      previous=top;
     });
    }
    point(a,entry,colors.blue,3.5);
    if(p.exitPrice!==null)point(end,y(p.exitPrice),colors.muted,3);
   }
   for(const p of shown)if(p!==active)drawBox(p);
   drawBox(active);
   const center=x(active.key),hi=y(bar.high),lo=y(bar.low);
   if(center>=0&&center<=width&&hi!=null&&lo!=null){
    const w=Math.max(7,Math.min(26,step*.8));
    ctx.strokeStyle=colors.blue;ctx.lineWidth=2;
    ctx.strokeRect(center-w/2,hi-4,w,Math.max(9,lo-hi+8));
    label('策略信号 K',center+5,17,colors.blue);
   }
   ctx.restore();
  });
 }};
 const views=[{zOrder:()=>'top',renderer:()=>renderer}];
 series.attachPrimitive({paneViews:()=>views,attached:api=>{redraw=api.requestUpdate;}});
 return nextState=>{state=nextState;redraw();};
}
