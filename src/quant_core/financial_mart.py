"""财务事件 Mart 和时点查询；交易样本仅由既有 Mart 的证券日左连接生成。"""

from pathlib import Path
import uuid

import duckdb
import numpy as np
import pandas as pd

from .infra.hashing import fingerprint
from .config import within_root
from .financial_factors import (
    FACTORS,
    FLOW_FIELDS,
    MAX_REPORT_AGE,
    VERSION,
    FinancialState,
    Missing,
    disclosed_states,
    event_stream,
)
from .financial_fields import NATIVE
from .financial_warehouse import RULE, read_core
from .financial_field_facts import EDITION, field_event_stream, field_states
from .infra.artifacts import json_new, utc_now
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .replay_inputs import FrozenReader


def build_mart(settings, core_path):
    core, parts, cell_path, _ = read_core(settings, core_path)
    deps = dict(
        core=file_reference(settings, core_path),
        policy=RULE,
        factors=VERSION,
        max_age_days=MAX_REPORT_AGE,
        implementation={
            n: sha256(Path(__file__).with_name(n)) for n in ('financial_factors.py', 'financial_mart.py')
        },
    )
    v3 = core.get('edition') == EDITION
    if v3:
        deps.update(field_policy=EDITION, field_journal=core['field_journal'])
    root = settings.mart / ('financial_factors_v3' if v3 else 'financial_factors_v1') / fingerprint(deps)
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / 'manifest.json'
    with exclusive_file_lock(root / 'build.lock'):
        if manifest.exists():
            read_mart(settings, manifest)
            return manifest
        with duckdb.connect(config={'threads': 2}) as con:
            if v3:
                journal = FrozenReader(settings).file(core['field_journal'])
                events = field_event_stream(con.execute('SELECT * FROM read_parquet(?)', [str(journal)]).df())
            else:
                checks = con.execute('SELECT * FROM read_parquet(?)', [str(cell_path)]).df()
                ids = sorted(set(checks.loc[checks.admission_class.eq('B'), 'security_id']))
                archive = con.execute(
                    'SELECT * FROM read_parquet(?) WHERE security_id IN (SELECT unnest(?))', [parts, ids]
                ).df()
                events = event_stream(archive, checks)
        if events.empty:
            raise ValueError('没有逐字段原公告证据，财报因子发布受阻')
        if events.duplicated(['security_id', 'usable_from']).any():
            raise ValueError('财务事件键重复')
        path = root / ('events-' + uuid.uuid4().hex + '.parquet')
        parquet_new(events, path)
        json_new(
            manifest,
            dict(
                kind='financial_factor_mart_v1',
                status='complete',
                created_at=utc_now(),
                dependencies=deps,
                cutoff=core['cutoff'],
                inputs=core['inputs'],
                research_ready=False,
                security_count=events.security_id.nunique(),
                events=len(events),
                partition=file_reference(settings, path),
                event_valid={k: int(events[k].notna().sum()) for k in FACTORS},
                admission=EDITION if v3 else 'B_only_field_matched; prospective_A_count_zero',
            ),
        )
    return manifest


def read_mart(settings, path):
    reader = FrozenReader(settings)
    manifest = reader.json(file_reference(settings, path))
    if (
        manifest['kind'] != 'financial_factor_mart_v1'
        or manifest['status'] != 'complete'
        or path.parent.name != fingerprint(manifest['dependencies'])
    ):
        raise ValueError('财务因子来源版本不符')
    reader.file(manifest['dependencies']['core'])
    return manifest, reader.file(manifest['partition'])


def join_signals(anchor, events):
    """保留完整候选键、行序和信号钟。按证券向后查找最近的已可用事件。"""
    if anchor.feature_available_at.dt.tz is None or events.usable_from.dt.tz is None:
        raise ValueError('财报信号时钟必须带时区')
    if (
        anchor.duplicated(['security_id', 'feature_available_at']).any()
        or events.duplicated(['security_id', 'usable_from']).any()
    ):
        raise ValueError('财报信号或事件键不唯一')
    if anchor.security_id.isna().any() or events.security_id.isna().any():
        raise ValueError('时点连接缺少稳定证券身份')
    # DuckDB 空结果的证券列可能是 object，而单证券查询是 pandas StringDtype。
    left = anchor.assign(_ordinal=np.arange(len(anchor)), security_id=anchor.security_id.astype('string'))
    left['feature_available_at'] = left.feature_available_at.dt.tz_convert('UTC').astype(
        'datetime64[us, UTC]'
    )
    right = events.assign(security_id=events.security_id.astype('string'),
                          usable_from=events.usable_from.dt.tz_convert('UTC').astype('datetime64[us, UTC]'))
    out = pd.merge_asof(
        left.sort_values('feature_available_at'),
        right.sort_values('usable_from'),
        left_on='feature_available_at',
        right_on='usable_from',
        by='security_id',
        direction='backward',
    )
    out = out.sort_values('_ordinal').drop(columns='_ordinal').reset_index(drop=True)
    if len(out) != len(anchor) or (out.usable_from > out.feature_available_at).any():
        raise ValueError('财报时点连接改变候选键或越过信号时点')
    day = out.feature_available_at.dt.tz_convert('Asia/Shanghai').dt.tz_localize(None).dt.normalize()
    out['report_age_days'] = (day - out.report_end).dt.days.astype('Int64')
    for factor in FACTORS:
        status = factor + '_status'
        out[status] = out[status].fillna('no_admitted_disclosure')
        stale = out.report_age_days.gt(MAX_REPORT_AGE).fillna(False) & out[status].eq('valid')
        out.loc[stale, [factor, status]] = [np.nan, 'stale_report']
        out[factor + '_disclosure_age_days'] = (
            day - pd.to_datetime(out[factor + '_last_disclosure'])
        ).dt.days.astype('Int64')
    return out


def query(settings, mart_path, security, at, *, factor_only=False):
    decision = pd.Timestamp(at)
    if decision.tzinfo is None:
        raise ValueError('决策时点需要显式时区，例如 +08:00')
    decision = decision.tz_convert('Asia/Shanghai')
    meta, path = read_mart(settings, mart_path)
    if decision.date().isoformat() > meta['cutoff']:
        raise ValueError('决策日期超出本次采集截止日')
    core_path = within_root(settings.warehouse, meta['dependencies']['core']['path'])
    core, parts, cell_path, ids_path = read_core(settings, core_path)
    with duckdb.connect() as con:
        matches = con.execute(
            'SELECT DISTINCT security_id FROM read_parquet(?) WHERE stock_code=? OR security_id=?',
            [str(ids_path), security, security],
        ).fetchall()
        if len(matches) != 1:
            raise ValueError('代码/身份不属于该历史池或存在歧义')
        sid = matches[0][0]
        events = con.execute('SELECT * FROM read_parquet(?) WHERE security_id=?', [str(path), sid]).df()
        # 日期公告直到次日零点才可用。先裁去未来记录，再处理各报告期的版本。
        anchor = pd.DataFrame([dict(security_id=sid, feature_available_at=decision)])
        values = join_signals(anchor, events).iloc[0].to_dict()
        if factor_only:
            return dict(decision_at=decision, factors=values)
        archive = con.execute(
            'SELECT * FROM read_parquet(?) WHERE security_id=? AND announced_on < ?',
            [parts, sid, decision.date()],
        ).df()
        v3 = core.get('edition') == EDITION
        state_path = FrozenReader(settings).file(core['field_journal']) if v3 else cell_path
        checks = con.execute("SELECT * FROM read_parquet(?) WHERE security_id=? AND disclosure_date < ?",
                             [str(state_path), sid, decision.date().isoformat()]).df()
    state = FinancialState(fields=list(NATIVE))
    stream = field_states(checks,list(NATIVE)) if v3 else disclosed_states(archive, checks, fields=list(NATIVE))
    for _, current in stream:
        state = current
    reports = {}
    for q, fields in sorted(state.periods.items()):
        period = str(q).lower()
        selected = archive.loc[
            archive.report_period.eq(period) & archive.announced_on.eq(state.disclosures[q])
        ]
        provenance = [
            'stock_code',
            'version_id',
            'content_sha256',
            'if_adjusted',
            'retrieved_at',
            'raw_batch_id',
            'raw_ordinal',
        ]
        display = {}
        for field, fact in fields.items():
            if not isinstance(fact, tuple):
                display[field] = dict(value=None, reason=fact)
                continue
            display[field] = dict(value=fact[0], source=fact[1])
            if field in FLOW_FIELDS:
                try:
                    display[field]['single_quarter'] = state.single_quarter(field, q)
                except Missing as exc:
                    display[field].update(single_quarter=None, single_quarter_reason=str(exc))
        reports[period] = dict(
            announced_on=state.disclosures[q],
            reported_versions=selected[provenance].to_dict('records'),
            fields=display,
        )
    return dict(
        scope='company_filing_query; tradable rows require the frozen candidate day',
        factors=values,
        latest_report_period=str(max(state.periods)).lower() if state.periods else None,
        reports=reports,
    )
