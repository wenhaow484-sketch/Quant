export default function render({parentElement, data, setTriggerValue}) {
  const mount = parentElement.querySelector('.mount');
  const previous = mount.factorView;
  const saved = data.snapshot || {};
  const view = previous || {sort: saved.sort || 'floor', ascending: !!saved.ascending};
  mount.factorView = view;
  const lastScroll = mount.querySelector('.scroll')?.scrollTop || 0;
  mount.replaceChildren();
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  const toolbar = el('div', 'sortbar');
  toolbar.append(el('strong', '', data.phase + '期 · ' + data.years));
  const sortFloor = el('button', 'floor-sort');
  sortFloor.title = '取本区间 IC 和 RankIC 中较低的原值排序';
  toolbar.append(sortFloor);
  const scroller = el('div', 'scroll');
  const table = el('table', 'factor-compare');
  table.setAttribute('aria-label', data.phase + '期 ' + data.years + ' 因子比较');
  const head = table.createTHead().insertRow(), body = table.createTBody();
  const headers = new Map();
  const columns = [
    ['name','因子'], ['horizon','锁定预测期限'], ['ic',data.phase+'期 IC'],
    ['rank',data.phase+'期 RankIC'], ['result','后续两段都过线'],
  ];
  function sortBy(key) {
    view.ascending = view.sort === key ? !view.ascending : key === 'name';
    view.sort = key;
    draw();
    scroller.scrollTop = 0;
  }
  sortFloor.onclick = () => sortBy('floor');
  for (const [key, label] of columns) {
    const th = el('th', 'col-' + key), btn = el('button', '', label);
    th.scope = 'col';
    btn.onclick = () => sortBy(key);
    headers.set(key, {btn, th, label});
    th.append(btn); head.append(th);
  }
  const main = document.querySelector('[data-testid="stMain"]');
  const resultOrder = {pass:2, miss:1, unknown:0};
  function value(row) {
    return view.sort === 'result' ? resultOrder[row.tone] : row[view.sort];
  }
  function compare(a, b) {
    const left = value(a), right = value(b);
    if (left == null && right != null) return 1;
    if (right == null && left != null) return -1;
    const delta = typeof left === 'string' ? left.localeCompare(right, 'zh-CN') : (left ?? 0) - (right ?? 0);
    return (view.ascending ? delta : -delta) || a.key.localeCompare(b.key);
  }
  function open(row) {
    setTriggerValue('selection', {key:row.key, sort:view.sort, ascending:view.ascending,
      listTop:scroller.scrollTop, mainTop:main?.scrollTop || 0});
    main?.scrollTo({top:0, behavior:'instant'});
  }
  function draw() {
    const activeFloor = view.sort === 'floor';
    sortFloor.textContent = '按双指标较低值' + (activeFloor ? (view.ascending ? ' ↑' : ' ↓') : ' 排序');
    sortFloor.setAttribute('aria-pressed', String(activeFloor));
    for (const [key, {btn, th, label}] of headers) {
      const selected = key === view.sort;
      th.setAttribute('aria-sort', selected ? (view.ascending ? 'ascending' : 'descending') : 'none');
      btn.textContent = label + (selected ? (view.ascending ? ' ↑' : ' ↓') : '');
    }
    body.replaceChildren();
    for (const row of [...data.rows].sort(compare)) {
      const tr = body.insertRow();
      tr.dataset.factor = row.key;
      const name = el('th', 'col-name'), button = el('button','factor-link',row.name);
      name.scope = 'row'; button.onclick = e => {e.stopPropagation(); open(row);};
      name.append(button, el('small','factor-status',row.status));
      tr.append(name);
      tr.onclick = () => open(row);
      tr.append(el('td','col-horizon',row.horizon == null ? '—' : row.horizon + ' 日'),
        el('td','col-ic',row.icText),el('td','col-rank',row.rankText));
      const later = el('td','col-result ' + row.tone);
      later.append(el('span','',row.result));
      if (row.reason) later.append(el('small','',row.reason));
      tr.append(later);
    }
  }
  draw(); scroller.append(table); mount.append(toolbar, scroller);
  if (data.restore && saved.key) {
    requestAnimationFrame(() => {
      scroller.scrollTop = saved.listTop || 0;
      const row = Array.from(body.rows).find(r => r.dataset.factor === saved.key);
      row?.querySelector('button')?.focus({preventScroll:true});
      main?.scrollTo({top:saved.mainTop || 0, behavior:'instant'});
    });
  } else {
    scroller.scrollTop = lastScroll;
  }
}
