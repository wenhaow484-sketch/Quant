export default function render({parentElement, data, setTriggerValue}) {
  const mount = parentElement.querySelector('.mount');
  const previous = mount.factorView;
  const saved = data.snapshot || {};
  const view = previous || {sort: saved.sort || 'floor', ascending: !!saved.ascending,
    page: data.restore ? (saved.page || 0) : 0, all: data.restore && !!saved.all,
    metrics: data.restore && !!saved.metrics};
  const filter = JSON.stringify([data.phase, data.category, data.rows.map(r => r.key)]);
  if (previous && view.filter !== filter) {
    view.page = 0;
    view.all = false;
  }
  view.filter = filter;
  mount.factorView = view;
  const size = window.matchMedia('(max-width:650px)').matches ? 3 : 4;
  const pages = Math.ceil(data.rows.length / size);
  const lastScroll = mount.querySelector('.scroll')?.scrollTop || 0;
  mount.replaceChildren();
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  const toolbar = el('div', 'sortbar');
  const pager = el('nav', 'pager');
  pager.setAttribute('aria-label', '因子翻页');
  const counter = el('span', 'page-count');
  counter.setAttribute('aria-live', 'polite');
  function control(label, text, step) {
    const button = el('button', '', text);
    button.setAttribute('aria-label', label);
    button.onclick = () => {
      view.page += step;
      draw();
      scroller.scrollTop = 0;
      if (button.disabled) (step > 0 ? prev : next).focus({preventScroll:true});
    };
    return button;
  }
  const prev = control('上一页', '‹', -1), next = control('下一页', '›', 1);
  const expand = el('button', 'expand');
  expand.onclick = () => {view.all = !view.all; view.page = 0; draw(); scroller.scrollTop = 0;};
  pager.append(expand, prev, counter, next);
  const sortFloor = el('button', 'floor-sort');
  sortFloor.title = '取本区间 IC 和 RankIC 中较低的原值排序';
  const metrics = el('button', 'metrics');
  metrics.onclick = () => {
    view.metrics = !view.metrics;
    if ((view.metrics && view.sort === 'status') || (!view.metrics && ['ic','rank'].includes(view.sort))) {
      view.sort = 'floor';
      view.ascending = false;
      view.page = 0;
    }
    draw();
  };
  const modes = el('div', 'modes');
  modes.append(metrics, sortFloor);
  toolbar.append(modes, pager);
  const scroller = el('div', 'scroll');
  const table = el('table', 'factor-compare');
  table.setAttribute('aria-label', data.phase + '期 ' + data.years + ' 因子比较');
  const head = table.createTHead().insertRow(), body = table.createTBody();
  const headers = new Map();
  const columns = [
    ['name','因子'], ['status','准入'], ['horizon','期限','锁定预测期限'], ['ic','IC',data.phase+'期 IC'],
    ['rank','RankIC',data.phase+'期 RankIC'], ['result','后续两段','后续两段都过线'],
  ];
  function sortBy(key) {
    view.ascending = view.sort === key ? !view.ascending : key === 'name';
    view.sort = key;
    view.page = 0;
    draw();
    scroller.scrollTop = 0;
  }
  sortFloor.onclick = () => sortBy('floor');
  for (const [key, label, full] of columns) {
    const th = el('th', 'col-' + key), btn = el('button', '', label);
    th.scope = 'col';
    if (full) {btn.setAttribute('aria-label', full); btn.title = full;}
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
      page:view.page, all:view.all, metrics:view.metrics, listTop:scroller.scrollTop, mainTop:main?.scrollTop || 0});
    main?.scrollTo({top:0, behavior:'instant'});
  }
  function draw() {
    const activeFloor = view.sort === 'floor';
    metrics.textContent = view.metrics ? '只看结论' : '显示指标';
    metrics.setAttribute('aria-pressed', String(!!view.metrics));
    sortFloor.textContent = '较低值' + (activeFloor ? (view.ascending ? ' ↑' : ' ↓') : '排序');
    sortFloor.hidden = !view.metrics;
    table.classList.toggle('summary', !view.metrics);
    sortFloor.setAttribute('aria-pressed', String(activeFloor));
    for (const [key, {btn, th, label}] of headers) {
      th.hidden = (key === 'status' && view.metrics) || (['ic','rank'].includes(key) && !view.metrics);
      const selected = key === view.sort;
      th.setAttribute('aria-sort', selected ? (view.ascending ? 'ascending' : 'descending') : 'none');
      btn.textContent = label + (selected ? (view.ascending ? ' ↑' : ' ↓') : '');
    }
    body.replaceChildren();
    const sorted = [...data.rows].sort(compare);
    // A detail may have been opened on a different screen width.
    if (data.restore && saved.key && !view.restored) {
      const index = sorted.findIndex(row => row.key === saved.key);
      if (index >= 0 && !view.all) view.page = Math.floor(index / size);
      view.restored = true;
    }
    view.page = Math.max(0, Math.min(pages - 1, view.page));
    const start = view.page * size;
    const visible = view.all ? sorted : sorted.slice(start, start + size);
    counter.textContent = view.all || pages === 1 ? '共 ' + sorted.length + ' 项' : (view.page + 1) + ' / ' + pages;
    prev.disabled = view.page === 0;
    next.disabled = view.page === pages - 1;
    prev.hidden = next.hidden = pages === 1 || view.all;
    expand.hidden = pages === 1;
    expand.textContent = view.all ? '分页' : '全部展开';
    for (const row of visible) {
      const tr = body.insertRow();
      tr.dataset.factor = row.key;
      const name = el('th', 'col-name'), button = el('button','factor-link',row.name);
      name.scope = 'row'; button.onclick = e => {e.stopPropagation(); open(row);};
      name.append(button);
      if (view.metrics && ['all','later','failed'].includes(data.category)) name.append(el('small','factor-status',row.status));
      tr.append(name);
      tr.onclick = () => open(row);
      if (!view.metrics) tr.append(el('td','col-status',row.status));
      tr.append(el('td','col-horizon',row.horizon == null ? '—' : row.horizon + ' 日'));
      if (view.metrics) tr.append(el('td','col-ic',row.icText),el('td','col-rank',row.rankText));
      const later = el('td','col-result ' + row.tone);
      later.append(el('span','',row.tone === 'pass' ? '均过线' : row.tone === 'miss' ? '未过线' : row.result));
      if (row.reason) later.title = row.reason;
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
