"""薄适配器：财报事件左连原日候选，沿用原标签时钟、平均秩分组与研究任务。"""

from datetime import date
from itertools import combinations

import duckdb
import numpy as np
import pandas as pd

from .config import within_root
from .experiment_inputs import json_values
from .experiment_runner import PROJECTION, audit_sample_times
from .experiment_samples import classify_samples
from .factor_diagnostics import diagnostic_publication_summary, evaluate_factor_day, summarize
from .factor_registry import factor_record
from .financial_collection import HistoricalScope
from .financial_factors import FACTORS
from .financial_mart import join_signals, read_mart
from .frozen_inputs import frozen_history_inputs
from .frozen_source import implementation_record
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .infra.artifacts import file_reference
from .published_experiments import PublishedStudy, research_sources
from .research_workflow import now

METHOD = 'financial-disclosure-single-factor-v1'
FILES = (
    'financial_factors.py',
    'financial_mart.py',
    'financial_diagnostics.py',
    'factor_diagnostics.py',
    'factor_registry.py',
    'experiment_samples.py',
    'experiment_runner.py',
    'ml_experiment.py',
)


def financial_request(settings, mart_path, start, end, source_id='quarterly_v1'):
    if date.fromisoformat(start) > date.fromisoformat(end):
        raise ValueError('诊断日期倒置')
    return dict(
        method=METHOD,
        source_id=source_id,
        source=research_sources()[source_id]['comparison'],
        financial_mart=file_reference(settings, mart_path),
        stage='diagnostic',
        start=start,
        end=end,
        groups=5,
        min_samples=20,
        factor_ids=list(FACTORS),
        implementation=implementation_record(FILES)['files_sha256'],
    )


def compute_financial_diagnostic(settings, request, directory, progress):
    path = within_root(settings.warehouse, request['financial_mart']['path'])
    if request != financial_request(settings, path, request['start'], request['end'], request['source_id']):
        raise ValueError('财务诊断来源/公式/评价参数未经核验')
    mart, partition = read_mart(settings, path)
    study = PublishedStudy(settings, request['source'])
    scope = HistoricalScope(settings)
    if mart['inputs'] != scope.inputs or study.plan.inputs['acceptance'] != scope.inputs['acceptance']:
        raise ValueError('财务版本与量价共同分母冲突')
    if (
        not study.plan.dates['signal_start']
        <= request['start']
        <= request['end']
        <= min(mart['cutoff'], study.plan.dates['signal_end'])
    ):
        raise ValueError('诊断窗口超出冻结来源')
    _, _, _, calendar, snapshot = frozen_history_inputs(settings, scope.inputs['acceptance'])
    moment = now()
    daily, own_daily, strata, reasons, coverage, correlations, own_strata = [], [], [], [], [], [], []
    periods = pd.period_range(request['start'], request['end'], freq='M').astype(str)
    with duckdb.connect(config={'threads': 2, 'memory_limit': '512MB'}) as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        events = con.execute('SELECT * FROM read_parquet(?)', [str(partition)]).df()
        for period in periods:
            progress(f'财务披露分区 {period}')
            frame = con.execute(
                'SELECT ' + ','.join(PROJECTION) + ' FROM read_parquet(?) WHERE trade_date BETWEEN ? AND ?',
                [str(scope.months[period]), request['start'], request['end']],
            ).df()
            audit_sample_times(frame, calendar)
            frame = classify_samples(frame, study.plan)
            frame = frame.loc[frame.stage.eq(request['stage'])].copy()
            frame['observed'] &= frame.label_open_post_available_at_20.le(pd.Timestamp(moment))
            frame = join_signals(frame, events)
            for day, group in frame.groupby('trade_date', sort=True):
                own = group.loc[group.entry_candidate]
                common = group.loc[group.scorable]
                coverage.append(
                    dict(
                        trade_date=day,
                        mart_rows=len(group),
                        entry_candidates=len(own),
                        price_volume_candidates=len(common),
                        common_all_financial=int(common[list(FACTORS)].notna().all(axis=1).sum()),
                    )
                )
                for factor in FACTORS:
                    for pool, results, tiers_out in [(own, own_daily, own_strata), (common, daily, strata)]:
                        result, tiers = evaluate_factor_day(
                            pool, factor, request['groups'], request['min_samples'], trade_date=day
                        )
                        results.append(result)
                        tiers_out.extend(tiers)
                    counts = group.groupby(
                        ['entry_candidate', 'scorable', factor + '_status'], dropna=False
                    ).size()
                    for (entry, base, reason), n in counts.items():
                        reasons.append(
                            dict(
                                trade_date=day,
                                factor_id=factor,
                                entry_candidate=entry,
                                common_candidate=base,
                                reason=reason, kind='factor',
                                rows=n,
                            )
                        )
                unknown = common.loc[~common.observed]
                label_reasons = np.where(~unknown.label_open_post_valid_20, 'label_invalid',
                                         'not_mature_by_stage_or_evaluation')
                for reason, n in pd.Series(label_reasons).value_counts().items():
                    reasons.append(dict(trade_date=day, factor_id='all', entry_candidate=True,
                                        common_candidate=True, reason=reason, rows=int(n), kind='label'))
                for left, right in combinations(FACTORS, 2):
                    valid = common[[left, right]].dropna()
                    enough = len(valid) >= request['min_samples'] and valid.nunique().gt(1).all()
                    correlations.append(
                        dict(
                            trade_date=day,
                            left=left,
                            right=right,
                            pairs=len(valid),
                            spearman=valid.rank().corr().iloc[0, 1] if enough else np.nan,
                        )
                    )
    if not daily:
        absent = pd.DataFrame(columns=['factor_id', 'rank_ic', 'candidates', 'pairs', 'status'])
        table = directory/'reasons.parquet'
        parquet_new(pd.DataFrame([dict(kind='coverage', reason='no_candidate_dates', rows=0)]), table)
        diagnostic_publication_summary(absent, directory, request,
            {'reasons': dict(path=table.name, sha256=sha256(table), rows=1)})
    daily = pd.DataFrame(daily)
    tables = dict(
        daily=daily,
        yearly=summarize(daily),
        strata=pd.DataFrame(strata),
        coverage=pd.DataFrame(coverage),
        reasons=pd.DataFrame(reasons),
        correlations=pd.DataFrame(correlations),
        own_daily=pd.DataFrame(own_daily),
        own_strata=pd.DataFrame(own_strata),
    )
    outputs = {}
    for name, frame in tables.items():
        path_out = directory / (name + '.parquet')
        parquet_new(frame, path_out)
        outputs[name] = dict(path=path_out.name, sha256=sha256(path_out), rows=len(frame))
    scope.reader.confirm_unchanged()
    if implementation_record(FILES)['files_sha256'] != request['implementation']:
        raise ValueError('财务诊断期间实现发生变化')
    summary = diagnostic_publication_summary(daily, directory, request, outputs)
    report = dict(
        kind='single_factor_diagnostic_v1',
        status='complete',
        computation_status='complete',
        evaluation_status='evaluated' if all(v['valid_days'] for v in summary.values()) else 'partially_evaluated',
        method=METHOD,
        research_ready=False,
        generated_at=now(),
        evaluated_at=moment,
        request=request,
        source=study.reference,
        calendar=snapshot,
        factors=[factor_record(k) for k in FACTORS],
        outputs=outputs,
        summary=summary,
        inputs=[
            request['financial_mart'],
            mart['partition'],
            mart['dependencies']['core'],
            *scope.reader.inputs.values(),
            *study.reader.inputs.values(),
        ],
        implementation=implementation_record(FILES),
        interpretation='以原公告有逐字段证据的历史证券作有界报价诊断。结论受披露窗口和覆盖限制，未做模型或组合试验。',
        binning='先按因子平均秩分组，再统计成熟的20日开盘报价标签；共同候选与因子自身可用范围分别报告。',
    )
    json_new(directory / 'report.json', json_values(report))
    return dict(path='report.json', sha256=sha256(directory / 'report.json'))
