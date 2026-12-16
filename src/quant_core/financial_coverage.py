"""逐冻结证券日验证两项财务因子的可用性。不读取收益、标签或预测。"""

from collections import defaultdict
import json
from pathlib import Path
import uuid

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT, within_root
from .financial_collection import HistoricalScope
from .financial_factors import FACTORS, MAX_REPORT_AGE
from .financial_mart import join_signals, read_mart
from .financial_warehouse import read_core
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .replay_inputs import FrozenReader

PAIR = ('net_profit_to_assets_ttm', 'operating_cash_to_assets_ttm')
CURRENT = ('net_profit', 'operating_cashflow', 'total_assets')
COUNTS = (
    'original_rows',
    'raw_periods_ready',
    'current_fields',
    'profit_current',
    'cash_current',
    'assets_current',
    'profit_valid',
    'cash_valid',
    'joint_valid',
    'baseline_joint',
    'profit_stale',
    'cash_stale',
    'joint_without_stale',
)


def reason_group(status):
    for prefix, name in [
        ('no_admitted', 'no_admitted_disclosure'),
        ('missing_history', 'missing_history'),
        ('missing_supplier', 'missing_supplier_version'),
        ('unverified', 'unverified_version'),
        ('same_day', 'conflict'),
        ('independent_check_failed', 'independent_check_failed'),
        ('unresolved_correction', 'unresolved_correction'),
        ('cross_filing', 'accounting_basis'),
        ('not_applicable', 'not_applicable'),
        ('field_missing', 'field_missing'),
        ('negative_', 'denominator_invalid'),
        ('zero_', 'denominator_invalid'),
    ]:
        if status.startswith(prefix):
            return name
    return status


def raw_period_sql():
    # 只检验当时出现过所需报告季；金额、合并范围、公告核准另计。
    return """
        CREATE TEMP TABLE raw_states AS
        WITH parsed AS (SELECT security_id, announced_on,
            cast(left(report_period,4) AS INTEGER)*4+cast(right(report_period,1) AS INTEGER)-1 AS q
            FROM read_parquet(?)), first_seen AS (
            SELECT security_id,q,min(announced_on) AS first_day FROM parsed GROUP BY ALL),
        days AS (SELECT security_id,first_day,max(q) AS maxq FROM first_seen GROUP BY ALL),
        current_q AS (SELECT security_id,first_day,max(maxq) OVER(PARTITION BY security_id ORDER BY first_day) AS q FROM days)
        SELECT d.security_id, (d.first_day::DATE+1)::TIMESTAMP AT TIME ZONE 'Asia/Shanghai' AS usable_from,
          (p.first_day<=d.first_day AND (d.q%4=3 OR y.first_day<=d.first_day)) IS TRUE AS ready
        FROM current_q d LEFT JOIN first_seen p ON p.security_id=d.security_id AND p.q=d.q-4
        LEFT JOIN first_seen y ON y.security_id=d.security_id AND y.q=d.q-d.q%4-1
    """


def read_events(con, path, current):
    cols = ['security_id', 'usable_from', 'report_end', 'report_period']
    for f in FACTORS:
        cols.extend((f, f + '_status', f + '_last_disclosure'))
    if current:
        cols.extend(f + '_current_verified' for f in CURRENT)
    return con.execute('SELECT ' + ','.join(cols) + ' FROM read_parquet(?)', [str(path)]).df()


def stages(anchor, dates):
    boundaries = [
        pd.Timestamp(dates[k])
        for k in ('train_start', 'validation_start', 'diagnostic_start', 'diagnostic_end')
    ]
    stage = pd.Series('outside', index=anchor.index)
    for tag, (start, end) in zip(('train', 'validation', 'diagnostic'), zip(boundaries, boundaries[1:])):
        stage.loc[anchor.earliest_decision_at.between(start, end, inclusive='left')] = tag
    return stage


def longest_run(periods):
    ordinals = sorted({pd.Period(p, freq='Q').ordinal for p in periods})
    runs = []
    for q in ordinals:
        if not runs or q != runs[-1][-1] + 1:
            runs.append([])
        runs[-1].append(q)
    if not runs:
        return 0, None, None
    longest = max(runs, key=len)
    return (
        len(longest),
        str(pd.Period(ordinal=longest[0], freq='Q')).lower(),
        str(pd.Period(ordinal=longest[-1], freq='Q')).lower(),
    )


def reduce_pool(frame, month, pool, stage, evidence_dates, origins=None):
    daily = frame.groupby('trade_date', sort=True)[list(COUNTS)].sum()
    rates = daily.joint_valid / daily.original_rows
    sufficient = frame.loc[frame.current_fields]
    joint = frame.loc[frame.joint_valid]
    used_states = joint[['security_id', 'usable_from']].drop_duplicates()
    source_events = set()
    for key in used_states.itertuples(index=False, name=None):
        if origins is not None:
            source_events.update(origins[key])
    summary = dict(
        month=month,
        pool=pool,
        stage=stage,
        **{k: int(v) for k, v in daily.sum().items()},
        days=len(daily),
        distinct_issuers=frame.security_id.nunique(),
        evidence_issuers=sufficient.security_id.nunique(),
        profit_current_issuers=frame.loc[frame.profit_current, 'security_id'].nunique(),
        cash_current_issuers=frame.loc[frame.cash_current, 'security_id'].nunique(),
        assets_current_issuers=frame.loc[frame.assets_current, 'security_id'].nunique(),
        profit_issuers=frame.loc[frame.profit_valid, 'security_id'].nunique(),
        cash_issuers=frame.loc[frame.cash_valid, 'security_id'].nunique(),
        joint_issuers=joint.security_id.nunique(),
        joint_report_periods=joint.report_period.nunique(),
        joint_issuer_periods=len(joint[['security_id', 'report_period']].drop_duplicates()),
        joint_event_states=len(used_states),
        joint_source_disclosures=len(source_events),
        new_verified_disclosures=len(
            evidence_dates.loc[evidence_dates.security_id.isin(frame.security_id.unique())]
        ),
        daily_mean_joint=float(rates.mean()),
        daily_p10_joint=float(rates.quantile(0.1)),
        daily_min_joint=float(rates.min()),
    )
    for label in ('profit', 'cash'):
        ratio = daily[label + '_valid'] / daily.original_rows
        summary.update(
            {
                f'daily_{k}_{label}': float(v)
                for k, v in [('mean', ratio.mean()), ('p10', ratio.quantile(0.1)), ('min', ratio.min())]
            }
        )
    return summary, daily.reset_index().assign(month=month, pool=pool, stage=stage)


def coverage(settings, config_path, mart_path, acceptance_path):
    cfg = json.loads(config_path.read_text(encoding='utf8'))
    stage_path = within_root(PROJECT_ROOT, cfg['stage_plan'])
    study = json.loads(stage_path.read_text(encoding='utf8'))
    reader = FrozenReader(settings)
    mart, event_path = read_mart(settings, mart_path)
    v3 = 'field_policy' in mart['dependencies']
    receipt = json.loads(acceptance_path.read_text(encoding='utf8'))
    if (
        receipt['mart'] != file_reference(settings, mart_path)
        or cfg['factor_ids'] != list(PAIR)
        or cfg['max_report_age_days'] != MAX_REPORT_AGE
    ):
        raise ValueError('验收引用、因子或过期规则不匹配')
    core, parts, cells, _ = read_core(settings, reader.file(mart['dependencies']['core']))
    old = (dict(mart=core['dependencies']['previous_mart']) if v3 else
           json.loads(within_root(PROJECT_ROOT, cfg['baseline_release']).read_text(encoding='utf8')))
    base, old_events = read_mart(settings, reader.file(old['mart']))
    if v3 and base['dependencies']['core'] != core['dependencies']['previous_core']:
        raise ValueError('财务比较基线不属于同一原件发布')
    campaign = reader.json(core['dependencies']['campaign'])
    if reader.json(campaign['plan'])['config'] != cfg:
        raise ValueError('预设范围与财报证据不符')
    scope = HistoricalScope(settings)
    if (
        scope.inputs != mart['inputs']
        or base['inputs'] != scope.inputs
        or study['inputs']['acceptance'] != scope.inputs['acceptance']
    ):
        raise ValueError('冻结分母来源不符')
    deps = dict(
        mart=file_reference(settings, mart_path),
        baseline=old['mart'],
        acceptance=file_reference(settings, acceptance_path),
        config=sha256(config_path),
        stage_plan=sha256(stage_path),
        implementation=sha256(__file__),
        scope=scope.inputs['acceptance'],
    )
    if v3:
        deps['baseline_coverage'] = core['dependencies']['previous_coverage']
    root = settings.reports / ('financial_coverage_v3' if v3 else 'financial_coverage_v2') / fingerprint(deps)
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / 'manifest.json'
    with exclusive_file_lock(root / 'build.lock'):
        if manifest.is_file():
            for ref in json.loads(manifest.read_text(encoding='utf8'))['outputs'].values():
                reader.file(ref)
            return manifest
        summaries, all_daily, reasons = [], [], []
        changes, periods = [], []
        sequences, stage_issuers = defaultdict(set), defaultdict(set)
        with duckdb.connect(config={'threads': 2}) as con:
            con.execute("SET TimeZone='Asia/Shanghai'")
            con.execute(raw_period_sql(), [parts])
            events = read_events(con, event_path, True)
            previous = read_events(con, old_events, False)
            if v3:
                prior_report = reader.json(deps['baseline_coverage'])
                if prior_report['dependencies']['mart'] != old['mart']:
                    raise ValueError('旧覆盖报告的 Mart 不同')
                old_months = con.execute('SELECT * FROM read_parquet(?)',
                    [str(reader.file(prior_report['outputs']['monthly']))]).df()
                signatures = {}
                src = con.execute('SELECT security_id,usable_from,' + ','.join(f+'_sources' for f in PAIR)
                                  + ' FROM read_parquet(?)',[str(event_path)]).df()
                for sid, stamp, profit, cash in src.itertuples(index=False,name=None):
                    for metric, values in [('profit', [profit]), ('cash', [cash]), ('joint', [profit,cash])]:
                        used = [p for value in values for p in json.loads(value)]
                        flags = set()
                        if any(p.get('confirmed_without_supplier') for p in used):
                            flags.add('same_value_retained')
                        if any(p.get('source_type')=='official_filing' for p in used):
                            flags.add('official_field')
                        if any(p.get('action')=='revision' for p in used):
                            flags.add('revision')
                        signatures[sid,stamp,metric] = '+'.join(sorted(flags)) or 'other_verified_components'
            origins = {}
            source_sql = (
                'SELECT security_id,usable_from,'
                + ','.join(f + '_sources' for f in PAIR)
                + ' FROM read_parquet(?) WHERE '
                + ' AND '.join(f + ' IS NOT NULL' for f in PAIR)
            )
            source_rows = con.execute(source_sql, [str(event_path)]).df()
            for sid, stamp, p, c in source_rows.itertuples(index=False, name=None):
                origins[sid, pd.Timestamp(stamp)] = {
                    (sid, x['disclosure_date']) for source in (p, c) for x in json.loads(source)
                }
            disclosures = con.execute(
                "SELECT DISTINCT security_id,disclosure_date FROM read_parquet(?) WHERE admission_class='B' AND field IN (SELECT unnest(?))",
                [str(cells), list(CURRENT)],
            ).df()
            for month, path in sorted(scope.months.items()):
                anchor = con.execute(
                    '''SELECT a.security_id,a.trade_date,a.feature_available_at,a.earliest_decision_at,
                    a.entry_candidate,a.features_valid,coalesce(r.ready,false) AS raw_periods_ready
                    FROM read_parquet(?) a ASOF LEFT JOIN raw_states r
                    ON a.security_id=r.security_id AND a.feature_available_at>=r.usable_from
                    ORDER BY trade_date,security_id''',
                    [str(path)],
                ).df()
                frame = join_signals(anchor, events)
                before = join_signals(anchor, previous)
                fields = [x + '_current_verified' for x in CURRENT]
                frame['current_fields'] = frame[fields].eq(True).all(axis=1)
                for label, field in zip(('profit_current', 'cash_current', 'assets_current'), fields):
                    frame[label] = frame[field].eq(True)
                frame['profit_valid'], frame['cash_valid'] = (frame[f].notna() for f in PAIR)
                frame['joint_valid'] = frame.profit_valid & frame.cash_valid
                frame['baseline_joint'] = before[list(PAIR)].notna().all(axis=1)
                frame['profit_stale'], frame['cash_stale'] = (
                    frame[f + '_status'].eq('stale_report') for f in PAIR
                )
                frame['joint_without_stale'] = (frame.profit_valid | frame.profit_stale) & (
                    frame.cash_valid | frame.cash_stale
                )
                frame['original_rows'] = 1
                frame['stage'] = stages(frame, study['dates'])
                frame['common'] = (
                    frame.entry_candidate
                    & frame.features_valid
                    & frame.feature_available_at.lt(frame.earliest_decision_at)
                )
                month_docs = disclosures.loc[disclosures.disclosure_date.str.startswith(month)]
                if v3:
                    for vintage, panel in [('v2',before),('v3',frame)]:
                        valid = panel[list(PAIR)].notna()
                        mask = valid.any(axis=1)
                        selected = panel.loc[mask,['security_id','report_period']].assign(
                            profit=valid.iloc[:,0].loc[mask],cash=valid.iloc[:,1].loc[mask],
                            joint=valid.all(axis=1).loc[mask],stage=frame.stage.loc[mask])
                        periods.append(selected.groupby(['security_id','report_period','stage'],as_index=False)
                                       [['profit','cash','joint']].sum().assign(month=month,vintage=vintage))
                    for metric, fs in [('profit',PAIR[:1]),('cash',PAIR[1:]),('joint',PAIR)]:
                        was = before[list(fs)].notna().all(axis=1)
                        now = frame[list(fs)].notna().all(axis=1)
                        delta = frame.loc[was.ne(now),['security_id','usable_from','stage']].copy()
                        delta['change'] = now.loc[delta.index].map({True:'gained',False:'lost'})
                        for name, panel in [('old_status',before),('new_status',frame)]:
                            delta[name] = panel.loc[delta.index,fs[0]+'_status']
                            if len(fs)>1:
                                delta[name] = delta[name] + '|' + panel.loc[delta.index,fs[1]+'_status']
                        delta['source_evidence'] = [signatures.get((sid,t,metric),'no_verified_components')
                                                   for sid,t in zip(delta.security_id,delta.usable_from)]
                        cols = ['stage','change','old_status','new_status','source_evidence']
                        changes.append(delta.groupby(cols).size().rename('rows').reset_index()
                                       .assign(month=month,metric=metric))
                for pool, use in [
                    ('frozen', frame),
                    ('entry', frame.loc[frame.entry_candidate]),
                    ('common', frame.loc[frame.common]),
                ]:
                    groupings = [('all', use), *use.groupby('stage', sort=False)]
                    for stage, g in groupings:
                        summary, daily = reduce_pool(g, month, pool, stage, month_docs, origins)
                        summaries.append(summary)
                        all_daily.append(daily)
                        if pool == 'common' and stage != 'all':
                            stage_issuers[stage].update(g.loc[g.joint_valid, 'security_id'])
                        for factor in PAIR:
                            counts = g[factor + '_status'].value_counts()
                            reasons.extend(
                                dict(
                                    month=month,
                                    pool=pool,
                                    stage=stage,
                                    factor=factor,
                                    status=k,
                                    category=reason_group(k),
                                    rows=int(n),
                                )
                                for k, n in counts.items()
                                if n
                            )
                for sid, period in (
                    frame.loc[frame.joint_valid, ['security_id', 'report_period']]
                    .drop_duplicates()
                    .itertuples(index=False, name=None)
                ):
                    sequences[sid].add(period)
        monthly = pd.DataFrame(summaries)
        daily = pd.concat(all_daily, ignore_index=True)
        reason_table = pd.DataFrame(reasons)
        keys = ['month', 'pool', 'stage']
        denominator = monthly.set_index(keys).original_rows.sort_index()
        for factor in PAIR:
            explained = reason_table.loc[reason_table.factor.eq(factor)].groupby(keys).rows.sum().sort_index()
            # 确实为空的候选池没有任何原因行，但仍保留零分母的月份。
            if len(explained.index.difference(denominator.index)):
                raise ValueError('出现原始分母之外的原因记录')
            difference = explained.reindex(denominator.index, fill_value=0) - denominator
            if difference.ne(0).any():
                raise ValueError(f'{factor} 原因与分母的差额 {difference[difference.ne(0)].head().to_dict()}')
        split = monthly.loc[monthly.stage.ne('all')].groupby(['month', 'pool'])[list(COUNTS)].sum()
        all_stages = (
            monthly.loc[monthly.stage.eq('all')].set_index(['month', 'pool'])[list(COUNTS)].sort_index()
        )
        if (len(split.index.difference(all_stages.index))
                or split.reindex(all_stages.index, fill_value=0).ne(all_stages).any().any()
                or (monthly.joint_valid > monthly.current_fields).any()):
            raise ValueError('阶段分母或当期证据数与最终覆盖不一致')
        runs = pd.DataFrame(
            [
                dict(
                    security_id=sid,
                    quarters=len(q),
                    observed_periods=','.join(sorted(q)),
                    longest=n,
                    first=start,
                    last=end,
                )
                for sid, q in sequences.items()
                for n, start, end in [longest_run(q)]
            ],
            columns=['security_id', 'quarters', 'observed_periods', 'longest', 'first', 'last'],
        )
        common = monthly.loc[monthly.pool.eq('common') & monthly.stage.eq('all')]
        gate = cfg['broad_model_gate']
        phases = ('train', 'validation', 'diagnostic')
        stage_counts = {k: len(stage_issuers[k]) for k in phases}
        periods_ok = all(
            receipt['independent_factors'][f]['by_quarter'].get(q, 0)
            >= cfg['campaign_goal']['min_real_nonannual_calculations_per_quarter']
            for f in PAIR
            for q in ('q1', 'q2', 'q3')
        )
        continuity = int(runs.longest.ge(cfg['campaign_goal']['consecutive_quarters']).sum())
        direct = receipt.get('independent_pdf_engine', {})
        direct_pairs = {
            (r['period'][-2:], r['factor']) for r in direct.get('results', []) if r['status'] == 'matched'
        }
        direct_ok = all((q, f) in direct_pairs for q in ('q1', 'q2', 'q3') for f in PAIR)
        model_ok = (
            len(common) == gate['minimum_months']
            and common.daily_mean_joint.ge(gate['min_monthly_mean_joint_rate']).all()
            and common.daily_p10_joint.ge(gate['min_monthly_daily_p10_joint_rate']).all()
            and min(stage_counts.values()) >= gate['min_distinct_joint_issuers_per_stage']
            and periods_ok
            and direct_ok
        )
        scope.reader.confirm_unchanged()
        tables = dict(monthly=monthly, daily=daily, reasons=reason_table, consecutive=runs)
        if v3:
            transitions = pd.concat(changes,ignore_index=True)
            old_keys = old_months.set_index(keys).sort_index()
            new_keys = monthly.set_index(keys).sort_index()
            if (not old_keys.index.equals(new_keys.index) or not
                    old_keys.original_rows.equals(new_keys.original_rows) or not
                    old_keys.joint_valid.equals(new_keys.baseline_joint)):
                raise ValueError('新旧分母或逐月基线共同覆盖不一致')
            comparative = new_keys.loc[(slice(None),'frozen','all'),:].reset_index()
            for metric in ('profit','cash','joint'):
                valid = metric+'_valid'
                comparative['v2_'+valid] = old_keys.loc[(slice(None),'frozen','all'),valid].to_numpy()
                counts = transitions.loc[transitions.metric.eq(metric)].groupby(['month','change']).rows.sum()
                for change in ('gained','lost'):
                    comparative[metric+'_'+change] = [int(counts.get((m,change),0)) for m in comparative.month]
                if not (comparative[valid] - comparative['v2_'+valid]).equals(
                        comparative[metric+'_gained'] - comparative[metric+'_lost']):
                    raise ValueError('同一证券日的新增和退出无法对账')
            tables.update(comparison=comparative,transitions=transitions,
                          issuer_periods=pd.concat(periods,ignore_index=True))
        out = root / ('run-' + uuid.uuid4().hex)
        outputs = {}
        for k, table in tables.items():
            path = out / (k + '.parquet')
            parquet_new(table, path)
            outputs[k] = file_reference(settings, path)
        json_new(
            manifest,
            dict(
                kind='frozen_financial_coverage_v3' if v3 else 'frozen_financial_coverage_v2',
                dependencies=deps,
                outputs=outputs,
                months=len(common),
                distinct_paired_common_by_stage=stage_counts,
                issuers_with_consecutive_quarters=continuity,
                campaign_target_met=bool(
                    continuity >= cfg['campaign_goal']['issuers_with_run'] and periods_ok
                ),
                broad_model_eligible=bool(model_ok),
                independent_quarters_met=periods_ok,
                second_engine_reproduced_each_quarter=direct_ok,
            ),
        )
    return manifest


def public_table(settings, manifest, kind):
    """只导出月度聚合；原件、公司逐日值、因子收益和个人路径均不进入公开表。"""
    receipt = json.loads(manifest.read_text(encoding='utf8'))
    if receipt['kind'] not in ('frozen_financial_coverage_v2','frozen_financial_coverage_v3') or manifest.parent.name != fingerprint(
        receipt['dependencies']
    ):
        raise ValueError('覆盖清单指纹不符')
    reader = FrozenReader(settings)
    with duckdb.connect() as con:
        if kind == 'comparison':
            columns = ['month','original_rows'] + [prefix + suffix for prefix in ('profit','cash','joint')
                       for suffix in ('_valid','_gained','_lost')] + ['v2_'+x+'_valid' for x in ('profit','cash','joint')]
            columns += ['joint_issuers','joint_report_periods','daily_mean_joint','daily_p10_joint',
                        'profit_stale','cash_stale']
            return con.execute('SELECT '+','.join(columns)+' FROM read_parquet(?) ORDER BY month',
                               [str(reader.file(receipt['outputs']['comparison']))]).df()
        monthly = con.execute(
            "SELECT * FROM read_parquet(?) WHERE stage='all' ORDER BY month,pool",
            [str(reader.file(receipt['outputs']['monthly']))],
        ).df()
        if kind == 'monthly':
            full = monthly.loc[monthly.pool.eq('frozen')].set_index('month')
            entry = monthly.loc[monthly.pool.eq('entry')].set_index('month')
            common = monthly.loc[monthly.pool.eq('common')].set_index('month')
            counts = [
                'original_rows',
                'distinct_issuers',
                'raw_periods_ready',
                'current_fields',
                'evidence_issuers',
                'profit_current_issuers',
                'cash_current_issuers',
                'assets_current_issuers',
                'profit_valid',
                'cash_valid',
                'joint_valid',
                'joint_issuers',
                'joint_report_periods',
                'joint_issuer_periods',
                'new_verified_disclosures',
                'joint_source_disclosures',
                'baseline_joint',
                'profit_stale',
                'cash_stale',
                'joint_without_stale',
            ]
            rates = [f'daily_{s}_{f}' for f in ('profit', 'cash', 'joint') for s in ('mean', 'p10', 'min')]
            return (
                full[counts + rates]
                .join(entry[['original_rows', 'joint_valid']].add_prefix('entry_'))
                .join(
                    common[
                        [
                            'original_rows',
                            'profit_valid',
                            'cash_valid',
                            'joint_valid',
                            'joint_issuers',
                            'baseline_joint',
                            *rates,
                        ]
                    ].add_prefix('common_')
                )
                .reset_index()
            )
        if kind != 'reasons':
            raise ValueError('未知覆盖表')
        reasons = con.execute(
            "SELECT month,factor,category,sum(rows) AS n FROM read_parquet(?) WHERE pool='frozen' AND stage='all' GROUP BY ALL ORDER BY month,factor,category",
            [str(reader.file(receipt['outputs']['reasons']))],
        ).df()
    zero_categories = {
        'missing_history',
        'unverified_version',
        'conflict',
        'not_applicable',
        'denominator_invalid',
        'stale_report',
        'missing_supplier_version',
        'unresolved_correction',
        'field_missing',
        'no_admitted_disclosure',
        'valid',
    }
    columns = sorted(zero_categories | set(reasons.category))
    return (
        reasons.pivot(index=['month', 'factor'], columns='category', values='n')
        .reindex(columns=columns)
        .fillna(0)
        .astype('int64')
        .reset_index()
    )
