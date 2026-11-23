export default function render({parentElement, data, setStateValue}) {
  const root = parentElement.querySelector('.mount');
  const scroll = root.querySelector('.scroller')?.scrollLeft || 0;
  const previousListTop = root.querySelector('.month-options')?.scrollTop || 0;
  root.replaceChildren();
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const surface = el('div','surface timeline-surface'), legend = el('div','legend'), tip = el('div','tip');
  tip.setAttribute('role','tooltip');
  const bands = [['full','100%'],['near','99% 至不足 100%'],['high','90% 至不足 99%'],
    ['mid','50% 至不足 90%'],['low','大于 0 至不足 50%'],['zero','全缺'],['empty','无合格样本'],['unknown','来源待核']];
  if(data.market) bands.splice(7,1,['waiting','因子待发布'],['unknown','Core 待验收']);
  for (const [cls,title] of bands) {
    const label=el('span');label.append(el('i',cls),document.createTextNode(title));legend.append(label);
  }
  const scroller=el('div','scroller'), table=el('table','heat');
  const singleYear = new Set(data.months.map(m => m.slice(0,4))).size === 1;
  if(data.market || singleYear) table.style.minWidth = Math.max(620, 160+data.months.length*(singleYear ? 68 : 18))+'px';
  if(singleYear) table.classList.add('year-rates');
  table.setAttribute('aria-label','月度因子覆盖时间轴');
  const cols=el('colgroup');cols.append(el('col','label'));
  for (const _ of data.months) cols.append(el('col'));
  table.append(cols);
  const thead=table.createTHead(), years=thead.insertRow(), monthLabels=thead.insertRow();
  const first=el('th','label','因子 / 月份');first.rowSpan=2;years.append(first);
  for (const year of new Set(data.months.map(m=>m.slice(0,4)))) {
    const th=el('th','yr',year);th.colSpan=data.months.filter(m=>m.startsWith(year)).length;years.append(th);
  }
  for (const m of data.months) monthLabels.append(el('th','mo', singleYear || ['01','04','07','10'].includes(m.slice(5))?m.slice(5):''));
  const body=table.createTBody(), fmt=n=>n.toLocaleString('zh-CN');
  let group='', active;
  const percentage = (ok,total) => (ok*100/total).toLocaleString('zh-CN',{maximumFractionDigits:4})+'%';
  function description(row, j) {
    const cell=row.cells[j], total=data.totals[j], month=data.months[j];
    const title=row.name+' · '+month;
    if(cell?.pending) return title+'\n'+cell.pending;
    if (!cell || total==null) return title+'\n来源待核 · '+(data.issues[month] || '该版本尚无登记匹配的统计');
    if (!total) return title+'\n无合格样本 · 有效 0 / 分母 0 · 缺失 0';
    const lines=[title,'有效 '+fmt(cell.ok)+' / '+fmt(total)+'  ·  '+percentage(cell.ok,total),'缺失 '+fmt(total-cell.ok)+' 个证券日'];
    for (const [why,n] of Object.entries(cell.why).sort((a,b)=>b[1]-a[1]))
      lines.push((data.reasons[why] || ('已记录原因 '+why))+' · '+fmt(n));
    return lines.join('\n');
  }
  function show(text,x,y) {
    tip.textContent=text;tip.classList.add('show');
    tip.style.left=Math.max(4,Math.min(x+10,innerWidth-tip.offsetWidth-8))+'px';
    tip.style.top=Math.max(4,Math.min(y+14,innerHeight-tip.offsetHeight-8))+'px';
  }
  function state(cell, total) {
    if (cell?.pending) return cell.pending === 'Core 待验收' ? 'unknown' : 'waiting';
    if (!cell || total == null) return 'unknown';
    if (total === 0) return 'empty';
    if (cell.ok === total) return 'full';
    if (cell.ok === 0) return 'zero';
    const ratio = cell.ok / total;
    return ratio >= .99 ? 'near' : ratio >= .9 ? 'high' : ratio >= .5 ? 'mid' : 'low';
  }
  const mobile = el('div','month-list-view');
  const picker = el('select','month-factor');
  picker.setAttribute('aria-label','查看因子月份');
  const label = el('label','month-factor-label','查看因子月份');
  label.append(picker);
  data.rows.forEach(row => {
    const opt = el('option', null, row.name);
    opt.value = row.key;
    picker.append(opt);
  });
  const chosen = data.selected;
  const cellKey = chosen ? chosen.factor + '/' + chosen.month : '';
  if (chosen && cellKey !== root.dataset.selectedCell) root.dataset.mobileFactor = chosen.factor;
  root.dataset.selectedCell = cellKey;
  if (data.rows.some(row => row.key === root.dataset.mobileFactor)) picker.value = root.dataset.mobileFactor;
  const monthsList = el('div','month-options');
  function populateMonths() {
    const row = data.rows.find(item => item.key === picker.value);
    monthsList.replaceChildren();
    if (!row) return;
    for (let j = data.months.length - 1; j >= 0; j--) {
      const month = data.months[j], cell = row.cells[j], total = data.totals[j];
      const button = el('button', 'month-item');
      button.type = 'button';
      button.dataset.pickMonth = month;
      button.setAttribute('aria-label', description(row, j));
      button.setAttribute('aria-pressed', String(chosen?.factor === row.key && chosen?.month === month));
      const status = cell?.pending || (!cell || total == null ? '来源待核'
        : total === 0 ? '无合格样本' : percentage(cell.ok, total));
      button.append(el('span', 'month-status ' + state(cell, total)), el('span', 'month-date', month),
        el('strong', 'month-value', status));
      button.onclick = () => setStateValue('cell', {factor: row.key, month});
      monthsList.append(button);
    }
  }
  picker.onchange = () => {
    root.dataset.mobileFactor = picker.value;
    populateMonths();
    monthsList.scrollTop = 0;
    if (chosen && chosen.factor !== picker.value) setStateValue('cell', {factor: picker.value, month: null});
  };
  populateMonths();
  mobile.append(label, monthsList);
  let previousButton;
  data.rows.forEach((row,i)=>{
    const tr=body.insertRow();if (group!==row.group && i) tr.className='section';group=row.group;
    const name=el('th','label',row.name);name.scope='row';name.title=row.name;tr.append(name);
    data.months.forEach((month,j)=>{
      const v=row.cells[j], n=data.totals[j], band=state(v,n);
      const td=el('td','cell'+(month.endsWith('-01')?' start':'')), btn=el('button',band);
      if (singleYear) {
        if (v?.pending) btn.textContent = band === 'unknown' ? '待验收' : '待发布';
        else if (!v || n == null) btn.textContent = '待核';
        else btn.textContent = n === 0 ? '无样本' : percentage(v.ok,n);
      }
      const selected=data.selected?.factor===row.key && data.selected?.month===month;
      btn.dataset.factor=row.key;btn.dataset.month=month;btn.type='button';btn.tabIndex=-1;
      if (selected || (!data.selected?.month && !i && !j)) {btn.tabIndex=0;active=btn;}
      btn.setAttribute('aria-pressed',String(selected));btn.setAttribute('aria-label',description(row,j));
      btn.onpointermove=e=>show(description(row,j),e.clientX,e.clientY);
      btn.onpointerleave=btn.onblur=()=>tip.classList.remove('show');
      btn.onfocus=()=>{if(previousButton) previousButton.tabIndex=-1;btn.tabIndex=0;previousButton=btn;
        const b=btn.getBoundingClientRect();show(description(row,j),b.x,b.bottom);};
      btn.onclick=()=>{setStateValue('cell',{factor:row.key,month});};
      btn.onkeydown=e=>{
        const delta={ArrowLeft:[0,-1],ArrowRight:[0,1],ArrowUp:[-1,0],ArrowDown:[1,0]}[e.key];
        if(delta){e.preventDefault();body.rows[i+delta[0]]?.cells[j+1+delta[1]]?.querySelector('button')?.focus();}
      };
      td.append(btn);tr.append(td);
    });
  });
  scroller.append(table);surface.append(mobile,legend,scroller,el('p','quality-help','点击月份，查看缺失原因和逐交易日记录。'),tip);root.append(surface);
  scroller.scrollLeft=scroll;monthsList.scrollTop=previousListTop;previousButton=active;
}
