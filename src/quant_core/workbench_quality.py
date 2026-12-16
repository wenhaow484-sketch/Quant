"""离线生成只含证券日计数的工作台索引。页面只读其清单及所选月。"""

from collections import Counter
from dataclasses import asdict
from pathlib import Path

import duckdb

from .infra.hashing import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .infra.artifacts import json_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .ml_coverage_queue import RELEASE, baseline, bind_ref, bind_shared, prior_releases
from .ml_coverage_panel import calculate, reason
from .ml_finance_panel import FEATURE_NAMES
from .infra.publication import PublicationReader
from .published_experiments import research_sources
from .style_panel import KEY
from .workbench_factors import active_factors


def catalog_stamp(items):
    return fingerprint([asdict(f) for f in items])


def summarize_rows(rows, items):
    """全池、各因子有效数和原因同分母。无候选时百分比由展示层置空。"""
    dates = sorted({str(day) for day, *_ in rows})
    index = {day: i for i, day in enumerate(dates)}
    totals = [None] * len(dates)
    entries = {f.key: [{'ok': 0, 'why': {}} for _ in dates] for f in items}
    for day, factor, why, n in rows:
        i = index[str(day)]
        if factor == '@pool':
            totals[i] = n
        elif why == '@ok':
            entries[factor][i]['ok'] += n
        else:
            entries[factor][i]['why'][why] = n
    if any(n is None for n in totals):
        raise ValueError('日分母缺失')
    summary = {}
    for key, series in entries.items():
        counts = Counter()
        for n, entry in zip(totals, series):
            if entry['ok'] + sum(entry['why'].values()) != n:
                raise ValueError('因子与日分母不一致：' + key)
            counts.update(entry['why'])
        summary[key] = {'ok': sum(v['ok'] for v in series), 'why': dict(sorted(counts.items()))}
    return {'dates': dates, 'totals': totals, 'factors': entries}, summary


def month_product(c, r, panels, month, v7ref, mart, market, out, items):
    previous = r.json(v7ref)
    o = previous['outputs']
    baseline(c, r, panels, month)
    bind_ref(c, r, 'observations', o['component_use'])
    c.execute(
        """CREATE OR REPLACE TEMP VIEW uses AS SELECT u.ord,u.role,p.amt FROM observations u JOIN proofs p
        USING(security_id,part,term,pub,route)"""
    )
    calculate(c)
    for name, ref in [
        ('f', o['model_features']),
        ('momentum', r.json(mart)['partition']),
        ('market_features', r.json(market)['partition']),
    ]:
        bind_ref(c, r, name, ref)
    # Unpublished factors still appear in both views. Only produce counts for columns
    # whose source, month and reason fields are actually available in this release.
    columns = {
        family: set(c.table(table).columns)
        for family, table in [('finance', 'f'), ('momentum', 'momentum'), ('market', 'market_features')]
    }
    items = [
        x
        for x in items
        if x.column in columns.get(x.source, set())
        and (not x.reason_column or x.reason_column in columns[x.source])
        and (x.source != 'finance' or FEATURE_NAMES.get(x.key) == x.column)
    ]
    fcols = [x for x in items if x.source == 'finance']
    scols = ','.join(f's.{x.key} AS value_{x.key},({reason(x.key)}) AS reason_{x.key}' for x in fcols)
    c.execute(
        f"""CREATE OR REPLACE TEMP TABLE fin AS SELECT s.security_id,s.stock_code,s.trade_date,{scols}
        FROM scored s LEFT JOIN clocks m ON (s.security_id,s.stock_code,s.signal_day)=(m.security_id,m.stock_code,m.signal_day)"""
    )
    fields = list(
        dict.fromkeys(
            alias + '.' + col
            for family, alias in [('momentum', 'm'), ('market', 'p')]
            for x in items
            if x.source == family
            for col in (x.column, x.reason_column)
            if col
        )
    )
    query_fields = ','.join(['f.*', f'a.* EXCLUDE({KEY})', *fields])
    c.execute(
        f"""CREATE OR REPLACE TEMP TABLE joined AS SELECT {query_fields}
        FROM f JOIN fin a USING({KEY}) JOIN momentum m USING({KEY}) JOIN market_features p USING({KEY})"""
    )
    n, keys = c.sql('SELECT count(*),count(DISTINCT(security_id,trade_date)) FROM joined').fetchall()[0]
    if n != keys or n != previous['statistics']['rows']:
        raise ValueError('量价与财务的原候选键不匹配：' + month)
    mismatches = ' OR '.join(f'{x.column} IS DISTINCT FROM value_{x.key}' for x in fcols)
    if c.sql('SELECT count(*) FROM joined WHERE ' + mismatches).fetchall()[0][0]:
        raise ValueError('逐日缺因复核与发布值不符：' + month)
    arms = []
    for x in items:
        missing = 'reason_' + x.key if x.source == 'finance' else (x.reason_column or "'unrecorded'")
        arms.append(
            f"('{x.key}',CASE WHEN isfinite({x.column}) THEN '@ok' ELSE coalesce({missing},'unrecorded') END)"
        )
    rows = c.sql(
        """SELECT trade_date::DATE,'@pool','@ok',count_if(price_volume_valid)::INT FROM joined GROUP BY 1
        UNION ALL SELECT trade_date::DATE,t.factor,t.why,count(*)::INT FROM joined CROSS JOIN LATERAL
        (VALUES """
        + ','.join(arms)
        + """) t(factor,why) WHERE price_volume_valid GROUP BY 1,2,3"""
    ).fetchall()
    daily, summary = summarize_rows([(d, k, w, n or 0) for d, k, w, n in rows], items)
    bind_ref(c, r, 'monthly_reasons', o['reasons'])
    archive = {k: dict() for k in FEATURE_NAMES}
    for k, w, n in c.sql('SELECT factor,why,eligible FROM monthly_reasons WHERE eligible>0').fetchall():
        archive[k][w] = n
    checks = {v['factor']: v for v in previous['statistics']['coverage'] if v['pool'] == 'price_volume'}
    for x in fcols:
        if summary[x.key]['why'] != archive[x.key] or summary[x.key]['ok'] != checks[x.key]['after']:
            raise ValueError('逐日与冻结月度覆盖或原因不一致：' + month + '/' + x.key)
        summary[x.key]['why'] = archive[x.key]
    joint = c.sql(
        'SELECT count(*) FROM joined WHERE price_volume_valid AND '
        + ' AND '.join('isfinite(' + col + ')' for col in FEATURE_NAMES.values())
    ).fetchall()[0][0]
    if (
        joint != checks['all_eight']['after']
        or sum(daily['totals']) != previous['statistics']['price_volume']
    ):
        raise ValueError('月度共同覆盖或分母不一致')
    path = out / 'days.json'
    json_new(path, daily)
    return {'daily': path}, {'total': sum(daily['totals']), 'joint': joint, 'factors': summary}


def build(settings):
    r = PublicationReader(settings)
    items = active_factors()
    v7 = read(RELEASE)
    panel = r.json(v7['panel'])
    evidence = r.json(v7['evidence'])['outputs']
    comparison = research_sources()['price_volume_v1']['comparison']
    study = r.json(comparison)
    model = r.json(study['experiments'][0])
    audit = r.json(model['feature_audit'])
    baseline_ref = study['configuration']['inputs']['baseline']
    marts = {r.json(ref)['period']: ref for ref in r.json(baseline_ref)['partitions']}
    market = {r.json(ref)['dependencies']['period']: ref for ref in audit['features']}
    if not (marts.keys() == market.keys() == panel['months'].keys()):
        raise ValueError('冻结月份不一致')
    deps = dict(
        finance=v7['panel'],
        market=comparison,
        feature_audit=model['feature_audit'],
        baseline=baseline_ref,
        registry=catalog_stamp(items),
        implementation=sha256(Path(__file__)),
        rules=sha256(Path(__file__).with_name('ml_coverage_panel.py')),
    )
    if (
        deps['rules'] != panel['dependencies']['engine']
        or sha256(Path(__file__).with_name('ml_coverage_queue.py'))
        != panel['dependencies']['rules']['ml_coverage_queue']
    ):
        raise ValueError('V7 金融规则和发布引用不一致')
    root = settings.reports / 'workbench_factor_quality_v1' / fingerprint(deps)
    months = {}
    with (
        exclusive_file_lock(settings.state / 'workbench-factor-quality.lock'),
        duckdb.connect(config={'threads': 3, 'memory_limit': '2200MB'}) as c,
    ):
        panels = prior_releases(r)
        bind_shared(c, r, panels)
        for name, key in [('proofs', 'proofs'), ('clocks', 'clock_audit'), ('market', 'market_audit')]:
            bind_ref(c, r, name, evidence[key])
        for month, ref in sorted(panel['months'].items()):
            folder = root / month
            inputs = dict(run=fingerprint(deps), finance=ref, mart=marts[month], market=market[month])
            checkpoint(
                settings,
                r,
                folder,
                inputs,
                lambda out: month_product(
                    c, r, panels, month, ref, marts[month], market[month], out, items
                ),
            )
            months[month] = file_reference(settings, folder / 'manifest.json')
        frozen = dict(
            kind='workbench_factor_quality_v1',
            dependencies=deps,
            months=months,
            series={x.key: asdict(x) for x in items},
        )
        path = root / 'manifest.json'
        if not path.exists():
            json_new(path, frozen)
        if read(path) != frozen:
            raise ValueError('已有工作台汇总与本次输入不符')
    return file_reference(settings, path)
