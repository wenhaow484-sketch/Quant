"""Resolve each selector against the recorded study, model and account identities."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path

from quant_core.lab_spec import ARCHIVES
from quant_core.lab_spec import resolved
from quant_core.published_experiments import PublicationReader, research_sources
from ui.report_sources import SOURCE_ERRORS, source_issue

FROZEN = {'price_volume_v1': '静态量价', 'quarterly_v1': '静态与季度更新'}
CATEGORIES = {'mine': '我的实验', 'example': '历史档案'}
_CATALOG_CACHE = {}


def _file_sig(path: Path):
    try:
        st = path.stat()
        return int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        return None


def _catalog_fingerprint(store):
    """计算仅覆盖实验/运行/命名与外部排名索引的轻量指纹，刻意忽略 lab_views 导航写入。"""
    from ui import rank_exit_history, rank_factor_study

    digest = hashlib.sha256()
    with store.connection(write=False) as con:
        if con is not None:
            existing = {
                row[0]
                for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for table, sql in (
                ('lab_studies', 'SELECT id, name, category FROM lab_studies ORDER BY id'),
                ('lab_runs', 'SELECT id, name, model_name, state, published FROM lab_runs ORDER BY id'),
                ('lab_memberships', 'SELECT run_id, study_id FROM lab_memberships ORDER BY run_id'),
                ('lab_names', 'SELECT model_id, name FROM lab_names ORDER BY model_id'),
                ('lab_account_names', 'SELECT run_id, case_index, name FROM lab_account_names ORDER BY run_id, case_index'),
            ):
                if table in existing:
                    digest.update(table.encode('utf-8'))
                    for row in con.execute(sql).fetchall():
                        digest.update(repr(tuple(row)).encode('utf-8'))
    return (
        str(store.settings.warehouse.resolve()),
        str(store.db.resolve()) if store.db.exists() else str(store.db),
        digest.hexdigest(),
        _file_sig(rank_exit_history.INDEX),
        _file_sig(rank_factor_study.INDEX),
    )


def cached_catalog(store):
    """按实验数据指纹返回进程缓存的 Catalog（导航点击命中 < 3 ms，重命名/新运行毫秒级失效）。"""
    key = _catalog_fingerprint(store)
    hit = _CATALOG_CACHE.get(key)
    if hit is not None:
        hit.store = store
        return hit
    built = Catalog(store)
    if len(_CATALOG_CACHE) >= 8:
        _CATALOG_CACHE.clear()
    _CATALOG_CACHE[key] = built
    return built


def local_date(value, clock=False):
    if not value:
        return '日期未记录'
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        return '日期未记录'
    return stamp.astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M' if clock else '%Y-%m-%d')


def dated_labels(entries):
    """Disambiguate repeated names without exposing storage IDs in a picker."""
    items = list(entries)
    by_day = Counter((title, local_date(stamp)) for _, title, stamp in items)
    seen = Counter()
    labels = {}
    for key, title, stamp in items:
        label = title + ' · ' + local_date(stamp, by_day[title, local_date(stamp)] > 1)
        seen[label] += 1
        labels[key] = label + (f'（{seen[label]}）' if seen[label] > 1 else '')
    return labels


def frozen_group(cell):
    return 'quarterly_v1' if '_' in cell else 'price_volume_v1'


class Catalog:
    def __init__(self, store):
        self.store = store
        self.studies = {s['id']: s for s in store.studies()}
        self.runs = {r['id']: r for r in store.list()}
        self.accounts = {}
        self.models = {}
        self.by_study = defaultdict(lambda: defaultdict(list))
        self.issues = defaultdict(list)
        self._archives = {}
        self.rank_accounts = {}
        names = store.account_names()
        for row in self.runs.values():
            if row['state'] != 'complete' or row['spec']['mode'] not in ('train', 'replay'):
                continue
            study = row['study_id']
            try:
                record = store.result(row['id'])
            except SOURCE_ERRORS as exc:
                self.issues[study].append(row['name'] + ' · ' + source_issue(exc))
                continue
            for i, item in enumerate(record['results']):
                pred = item['prediction']
                mid = pred['id']
                link = f"local/{row['id']}/{i}"
                self.accounts[link] = dict(study=study, model=mid, item=item, created=record['created'],
                                           run=row['id'], case_index=i, name=names.get(link, ''))
                self.by_study[study][mid].append(link)
                if mid in self.models and (row['spec']['mode'] != 'train' or self.models[mid]['owner'] == study):
                    continue
                frozen = pred.get('frozen_cell')
                own = row['spec']['mode'] == 'train'
                default_name = pred['name']
                if pred.get('algorithm')=='SingleFactor' and default_name==f"{pred['horizon']} 日 · 最佳单因子":
                    default_name = '最佳单因子'
                self.models[mid] = dict(name=store.model_name(mid, default_name), prediction=pred,
                    owner=study if own else (frozen_group(frozen) if frozen else None),
                    source=link if own else frozen, created=pred.get('trained_at') or pred.get('registered_at') or (record['created'] if own else None),
                    clock=('规则登记' if pred.get('algorithm') in ('IdentityHash','SingleFactor','EqualRank')
                           else '训练' if pred.get('trained_at') else ('归档登记' if frozen else '发布')))
        self._attach_rank_accounts()
        self._attach_factor_versions()

    def _attach_factor_versions(self):
        from ui import rank_factor_study
        if not rank_factor_study.INDEX.is_file():
            return
        registry = rank_factor_study.index()
        study = registry['study']
        if study not in self.studies:
            return
        reader = PublicationReader(self.store.settings)
        stamp = registry['published_date'] + 'T00:00:00+08:00'
        for factor, refs in registry['versions'].items():
            try:
                model, account = rank_factor_study.read_version(reader,registry,factor)
            except SOURCE_ERRORS as exc:
                self.issues[study].append(refs['name']+' · '+source_issue(exc))
                continue
            mid = refs['model']['sha256']
            link = 'rank-exit/'+refs['account']['sha256']
            self.models[mid] = dict(name=self.store.model_name(mid,model['name']), prediction=model, owner=study,
                                    source=None, created=stamp, clock='规则登记')
            self.by_study[study][mid] = []
            self.rank_accounts[link] = dict(study=study,model=mid,account=account,anchor=link,
                date=registry['published_date'],label='主板＋创业板 · 每日跌出前四卖出 · 佣金万一 · 初始 100 万元',
                period=account['start']+' 至 '+account['end'])

    def _attach_rank_accounts(self):
        from ui import rank_exit_history
        if not rank_exit_history.INDEX.is_file():
            return
        registered = rank_exit_history.index()
        binding = registered['related_fixed_account']
        anchor = self.accounts.get(binding['account'])
        if not anchor or anchor['study'] != binding['study']:
            return
        study, mid = anchor['study'], anchor['model']
        pred = self.models[mid]['prediction']
        source = self.store.result(anchor['run']).get('sources',{}).get('factor_mining',{})
        if (pred.get('algorithm')!='SingleFactor' or pred.get('score_factors')!=['mine_traded_money']
                or source.get('release')!=registered['admission']):
            self.issues[study].append('每日排名账户的评分公式或因子发布与版本不匹配')
            return
        reader = PublicationReader(self.store.settings)
        for rule, ref in registered['accounts'].items():
            try:
                rec = rank_exit_history.read_account(reader,registered,rule)
            except SOURCE_ERRORS as exc:
                self.issues[study].append(rule+' · '+source_issue(exc))
                continue
            spec = rec['spec']
            link = 'rank-exit/'+ref['sha256']
            title = rank_exit_history.account_title(spec)
            self.rank_accounts[link] = dict(study=study,model=mid,rule=rule,anchor=binding['account'],
                date=registered.get('account_dates',{}).get(rule,registered['published_date']), title=title,
                label=f"{title} · {rank_exit_history.commission_label(spec)} · 持仓 {spec['size']} 只 · 初始 {spec['initial']/10000:g} 万元",
                period=f"{rec['start']} 至 {rec['end']}")

    def rank_links(self, study, mid):
        return {k:v for k,v in self.rank_accounts.items() if (v['study'],v['model'])==(study,mid)}

    def frozen_date(self, group):
        if group not in self._archives:
            reader = PublicationReader(self.store.settings)
            report = reader.json(research_sources()[group]['comparison'])
            self._archives[group] = reader.json(report['registration']).get('registered_at')
        return self._archives[group]

    def model_entries(self, study):
        entries = []
        for mid in self.by_study[study]:
            model = self.models[mid]
            pred = model['prediction']
            horizon = '因子检验期限' if pred.get('algorithm')=='SingleFactor' else '预测期限'
            text = f"{model['name']} · {pred.get('algorithm', 'XGBoost')} · {horizon} {pred['horizon']} 日"
            stamp = model['created']
            if pred.get('frozen_cell'):
                stamp = self.frozen_date(model['owner'])
            entries.append((mid, text, stamp))
        return dated_labels(entries)

    def account_labels(self, study, mid):
        keys = self.by_study[study][mid]
        rank_links = self.rank_links(study,mid)
        specs = [resolved(self.accounts[k]['item']['spec']) for k in keys]
        differing = {field for field in ('start','stop','hold','interval','fees','segments','phase','stamp_policy','benchmark')
                     if any(s[field] != specs[0][field] for s in specs[1:])}
        entries = []
        for k, spec in zip(keys, specs):
            cash = spec['initial_cash']
            capital = f'{cash/10000:g} 万元' if cash >= 10000 and cash % 10000 == 0 else f'{cash:,.2f} 元'
            parts = [f"持仓 {spec['positions']} 只", ('初始 ' if rank_links else '') + capital]
            if rank_links:
                parts.insert(0,f"固定持有 {spec['hold']} 日")
            if differing & {'start','stop'}:
                parts.append(f"{spec['start']} 至 {spec['stop']}")
            if 'hold' in differing and not rank_links:
                parts.append(f"持有 {spec['hold']} 日")
            if 'interval' in differing:
                parts.append(f"每 {spec['interval']} 日调仓")
            if 'fees' in differing:
                f = spec['fees']
                parts.append(f"佣金万{f['commission']*10000:g} / 最低{f['minimum']:g}元 / 税万{f['stamp']*10000:g} / 滑点{f['slippage']*10000:g}bp")
            if 'segments' in differing:
                parts.append(f"{len(spec['segments'])} 段变更" if spec['segments'] else '固定费率')
            if 'stamp_policy' in differing:
                parts.append('日期印花税' if spec['stamp_policy']=='dated_cn_v1' else '自定义印花税')
            if 'benchmark' in differing:
                parts.append('基准 '+spec['benchmark'])
            if 'phase' in differing:
                parts.append('全部起点' if spec['phase'] < 0 else f"起点 {spec['phase']}")
            name = self.accounts[k]['name']
            entries.append((k, ' · '.join(([name] if name else []) + parts), self.accounts[k]['created']))
        return dated_labels(entries) | {k:v['label'] for k,v in rank_links.items()}

    def group_label(self, link, index):
        prefix = f'第 {index+1} 组'
        name = self.accounts[link]['name']
        return prefix + ' · ' + name if name else prefix

    def target(self, link):
        if not link:
            return {}
        if link in self.accounts:
            return self.accounts[link] | {'link': link}
        if link in self.rank_accounts:
            return self.rank_accounts[link] | {'link':link}
        parts = link.split('/')
        if (len(parts) == 3 and parts[0] == 'frozen' and parts[2] in ARCHIVES
                and parts[1] == frozen_group(parts[2])):
            return dict(study=parts[1], model=parts[2], link=link)
        raise ValueError('此结果链接未找到可核验的账户，请检查运行记录。')

    def counts(self, study):
        models = self.by_study[study]
        return len(models), sum(len(links)+len(self.rank_links(study,mid)) for mid,links in models.items())

    def event_dates(self,study):
        if study in FROZEN:
            return {local_date(self.frozen_date(study))}
        dates = {local_date(self.studies[study]['created'])}
        for mid,accounts in self.by_study[study].items():
            model = self.models[mid]
            if model['owner']==study:
                dates.add(local_date(model['created']))
            dates.update(local_date(self.accounts[key]['created']) for key in accounts)
            dates.update(v['date'] for v in self.rank_links(study,mid).values())
        dates.discard('日期未记录')
        return dates


def study_picker(catalog, scope, target=None, *, include_frozen=True, host=None, group_host=None):
    import streamlit as st
    from ui.view_state import select
    host = st if host is None else host
    group_host = st if group_host is None else group_host
    studies = catalog.studies
    forced = target.get('study') if target else None
    category = 'example' if forced in FROZEN else studies.get(forced, {}).get('category')
    group = select(catalog.store, scope, 'group', '实验目录', CATEGORIES,
                   default='mine' if any(s['category'] == 'mine' for s in studies.values()) or not include_frozen else 'example',
                   force=category, kind='radio', labeler=CATEGORIES.get, label_visibility='collapsed', host=group_host)
    entries = [(k, s['name'], s['created']) for k,s in studies.items() if s['category'] == group]
    if include_frozen and group == 'example':
        entries = [(k, name, catalog.frozen_date(k)) for k,name in FROZEN.items()] + entries
    labels = dated_labels(entries)
    if not labels:
        host.info('这里还没有实验。可以在「研究实验」新建。')
        return None
    return select(catalog.store, scope + '/' + group, 'study', '实验', labels, labeler=labels.get, force=forced,
                  host=host, mutable_labels=True)


def study_meta(catalog, study, model=None):
    import streamlit as st
    from ui.report_layout import esc
    frozen = study in FROZEN
    stamp = catalog.frozen_date(study) if frozen else catalog.studies[study]['created']
    if frozen:
        detail = '冻结研究档案'
    else:
        n, m = catalog.counts(study)
        detail = f'{n} 个训练版本　·　{m} 个回测账户'
    tags = f'<time>{esc("归档登记" if frozen else "实验创建")} {esc(local_date(stamp))}</time>'
    if model and not frozen:
        entry = catalog.models[model]
        date = entry['created'] or (catalog.frozen_date(entry['owner']) if entry['owner'] in FROZEN else None)
        tags += f'<time>模型{esc(entry["clock"])} {esc(local_date(date))}</time>'
    st.html(f'<div class="study-meta">{tags}<span>{esc(detail)}</span></div>')
    study_issues(catalog, study)


def study_issues(catalog, study):
    import streamlit as st
    for issue in catalog.issues.get(study, []):
        st.warning('运行档案待核 · ' + issue)
