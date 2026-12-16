export default function render({data,parentElement,setStateValue}) {
  const root=parentElement.querySelector('.mount'), records=data.rows;
  const prior=root.querySelector('canvas'), same=prior?.dataset.view===data.viewKey && prior?.dataset.account===data.account;
  const content=JSON.stringify([data.benchmark,Boolean(data.index),data.issues,records.length,data.name,data.stockLabels]);
  const stock=code=>data.stockLabels?.[code]??code;
  if (same && prior.dataset.content===content) {
    // A pin or zoom acknowledgement must not interrupt the next keyboard action or drag.
    prior.publish=setStateValue;
    const observer=new ResizeObserver(prior.drawCurve);
    observer.observe(prior);
    return ()=>observer.disconnect();
  }
  const selection=data.selection?.account===data.account?data.selection:{};
  const saved=same?prior.dataset.date:selection.date;
  const indexOf=date=>records.findIndex(r=>r.date===date);
  const first=indexOf(selection.start),last=indexOf(selection.end);
  const range=same?[Number(prior.dataset.left),Number(prior.dataset.right)]:
    first>=0&&last>=first?[first,last]:[0,records.length-1];
  const expanded = same && root.querySelector('.book details')?.open;
  root.replaceChildren();
  const el=(tag,cls,text)=>{const t=document.createElement(tag);if(cls)t.className=cls;if(text!==undefined)t.textContent=text;return t;};
  const wrap=el('div','surface'), legend=el('div','legend'), canvas=el('canvas','curve'),tip=el('div','tip'),book=el('div','book');
  const money=n=>n.toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
  const percent=n=>(n*100).toFixed(2)+'%', number=n=>n.toFixed(4);
  for(const [label,cls] of [[data.name,'line'],...(data.index?[[data.benchmark+' · 价格指数','line index']]:[])]) {
    const s=el('span','chart-key');s.append(el('i',cls),document.createTextNode(label));legend.append(s);
  }
  canvas.tabIndex=0;canvas.setAttribute('role','application');canvas.setAttribute('aria-label','净值曲线，左右方向键移日期，回车固定，拖动缩放，双击还原');
  canvas.dataset.account=data.account;canvas.dataset.view=data.viewKey;canvas.dataset.content=content;
  canvas.publish=setStateValue;tip.setAttribute('role','tooltip');
  wrap.append(legend,canvas,el('div','caption','点选查持仓和成交 · 拖动缩放 · 双击还原'),tip,book);root.append(wrap);
  let pinned=saved?records.findIndex(r=>r.date===saved):0;if(pinned<0)pinned=0;
  let [lo,hi]=range, hover=null,down=null;
  const persist=()=>canvas.publish('selection',{account:data.account,date:records[pinned].date,start:records[lo].date,end:records[hi].date});
  const left=50,right=15,top=18,bottom=32;
  const x=(i,w)=>left+(i-lo)/Math.max(1,hi-lo)*(w-left-right);
  const closest=offset=>Math.max(lo,Math.min(hi,Math.round(lo+(offset-left)/(canvas.clientWidth-left-right)*(hi-lo))));
  function draw() {
    const w=canvas.clientWidth,h=canvas.clientHeight,dpr=window.devicePixelRatio || 1;
    if(!w||!h)return;
    canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);
    const c=canvas.getContext('2d');c.scale(dpr,dpr);
    canvas.dataset.left=lo;canvas.dataset.right=hi;
    let min=1,max=1;
    for(let i=lo;i<=hi;i++){min=Math.min(min,records[i].nav,data.index?.[i]??Infinity);max=Math.max(max,records[i].nav,data.index?.[i]??-Infinity);}
    const pad=(max-min)*.09 || .05;min-=pad;max+=pad;
    const y=v=>top+(max-v)/(max-min)*(h-bottom-top);
    c.font='12px "Segoe UI", sans-serif';c.textBaseline='middle';
    for(let j=0;j<5;j++){const val=min+j/4*(max-min);const level=y(val);
      c.strokeStyle='#e0e8eb';c.lineWidth=1;c.beginPath();c.moveTo(left,level);c.lineTo(w-right,level);c.stroke();
      c.fillStyle='#516370';c.fillText(val.toFixed(2),3,level);}
    const ticks=w<520?3:6;
    for(let j=0;j<ticks;j++){const i=Math.round(lo+(hi-lo)*j/(ticks-1));const txt=records[i].date;
      c.fillText(txt,Math.max(2,Math.min(w-c.measureText(txt).width-1,x(i,w)-c.measureText(txt).width/2)),h-10);}
    const line=(fn,color,dash)=>{c.beginPath();c.strokeStyle=color;c.lineWidth=2;c.setLineDash(dash);
      for(let i=lo;i<=hi;i++){const px=x(i,w),py=y(fn(i));if(i===lo)c.moveTo(px,py);else c.lineTo(px,py);}c.stroke();c.setLineDash([]);};
    if(data.index)line(i=>data.index[i],'#aa7343',[5,3]);
    line(i=>records[i].nav,'#086d67',[]);
    const i=hover??pinned;
    if(i>=lo && i<=hi){const px=x(i,w);c.strokeStyle='#526779';c.lineWidth=1;c.setLineDash([3,3]);c.beginPath();c.moveTo(px,top);c.lineTo(px,h-bottom);c.stroke();c.setLineDash([]);
      c.fillStyle='#086d67';c.beginPath();c.arc(px,y(records[i].nav),4,0,2*Math.PI);c.fill();}
  }
  function makeTable(labels,rows) {
    const outer=el('div','book-scroll'),t=el('table'),thead=t.createTHead(),header=thead.insertRow();
    labels.forEach(v=>header.append(el('th','',v)));
    const tb=t.createTBody();rows.forEach(row=>{const tr=tb.insertRow();row.forEach(v=>tr.append(el('td','',v)));});outer.append(t);return outer;
  }
  function detail(i, open=true) {
    const r=records[i];canvas.dataset.date=r.date;book.replaceChildren();
    const day=el('details');
    const positions=r.holdings===null?'持仓待核':r.holdings.length?'持仓 '+r.holdings.length+' 只':'空仓';
    const fills=r.orders===null?'成交待核':'成交 '+r.orders.length+' 笔';
    const alerts=r.holdings?.some(h=>h.stale||h.overdue)||r.holdings===null||r.orders===null;
    day.open=Boolean(open||alerts);
    day.append(el('summary','',r.date+'　'+positions+' · '+fills),
      el('p','','收盘资产 '+money(r.equity)+' 元　现金 '+money(r.cash)+' 元　锁仓市值 '+money(r.locked)+' 元'));
    book.append(day);
    const cols=el('div','twocol'), holdings=el('div'),orders=el('div');
    holdings.append(el('h4','','收盘持仓'));orders.append(el('h4','','当日成交'));
    if(r.holdings===null) holdings.append(el('p','','持仓账本待核 · '+data.issues.holdings));
    else if(!r.holdings.length)holdings.append(el('p','','当日空仓，资产全部为现金。'));
    else holdings.append(makeTable(['证券','市值（元）','权重','锁仓状态','估值日'],r.holdings.map(h=>[stock(h.code),money(h.value),percent(h.weight),
      h.stale&&h.overdue?'估值滞后、到期未退':h.stale?'估值滞后':h.overdue?'到期未退':'正常',h.mark])));
    if(r.orders===null) orders.append(el('p','','成交账本待核 · '+data.issues.orders));
    else if(!r.orders.length)orders.append(el('p','','当日无成交。'));
    else orders.append(makeTable(['证券','方向','股数','成交额（元）','费用','滑点'],r.orders.map(o=>
      [stock(o.code),o.side==='buy'?'买入':'卖出',o.units.toLocaleString('zh-CN'),money(o.gross),money(o.fee),money(o.slippage)])));
    cols.append(holdings,orders);day.append(cols);
  }
  function show(i,cx,cy) {
    const r=records[i], txt=[r.date+'　成本后净值 '+number(r.nav),'现金 '+money(r.cash)+' 元'];
    if(data.index)txt.push(data.benchmark+'　'+number(data.index[i]));
    if(!r.holdings)txt.push('持仓账本待核');else if(!r.holdings.length)txt.push('当日空仓');else r.holdings.forEach(h=>txt.push(stock(h.code)+'　'+percent(h.weight)));
    tip.textContent=txt.join('\n');tip.classList.add('show');
    tip.style.left=Math.max(4,Math.min(cx+12,innerWidth-tip.offsetWidth-8))+'px';
    tip.style.top=Math.max(4,Math.min(cy+12,innerHeight-tip.offsetHeight-8))+'px';
  }
  canvas.onpointermove=e=>{const rect=canvas.getBoundingClientRect();hover=closest(e.clientX-rect.left);show(hover,e.clientX,e.clientY);draw();};
  canvas.onpointerleave=()=>{hover=null;tip.classList.remove('show');draw();};
  canvas.onpointerdown=e=>{down=closest(e.clientX-canvas.getBoundingClientRect().left);canvas.setPointerCapture(e.pointerId);};
  canvas.onpointercancel=()=>{down=null;};
  canvas.onpointerup=e=>{if(down===null)return;const i=closest(e.clientX-canvas.getBoundingClientRect().left);
    if(Math.abs(i-down)>3){lo=Math.min(i,down);hi=Math.max(i,down);}else{pinned=i;detail(i);}
    down=null;hover=null;tip.classList.remove('show');draw();persist();};
  canvas.ondblclick=()=>{lo=0;hi=records.length-1;draw();persist();};
  canvas.onkeydown=e=>{
    if(e.key==='Enter' || e.key===' '){e.preventDefault();pinned=hover??pinned;detail(pinned);draw();persist();}
    if(['ArrowLeft','ArrowRight','Home','End'].includes(e.key)){e.preventDefault();
      hover=e.key==='Home'?lo:e.key==='End'?hi:Math.min(hi,Math.max(lo,(hover??pinned)+(e.key==='ArrowLeft'?-1:1)));
      const rect=canvas.getBoundingClientRect();show(hover,rect.left+x(hover,rect.width),rect.top+20);draw();}
  };
  canvas.drawCurve=draw;
  detail(pinned,expanded || false);draw();const observer=new ResizeObserver(draw);observer.observe(canvas);
  return ()=>observer.disconnect();
}
