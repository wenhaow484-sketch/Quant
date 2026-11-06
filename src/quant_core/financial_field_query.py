"""只返回给定决策时点以前可见的字段事实、确认及阻断，后续修订须在后续时点查询。"""

import json
import re
import duckdb
import pandas as pd

from .financial_field_facts import EDITION
from .financial_fields import NATIVE
from .financial_factors import available_time
from .financial_warehouse import read_core
from .replay_inputs import FrozenReader


def field_versions(settings, core_path, security, period, field, at):
    core, _, checks, scope = read_core(settings, core_path)
    decision = pd.Timestamp(at)
    if (
        core.get('edition') != EDITION
        or field not in NATIVE
        or decision.tzinfo is None
        or not re.fullmatch(r'\d{4}q[1-4]', period)
    ):
        raise ValueError('字段历史查询需要 v3 发布、标准字段和带时区的决策时间')
    day = decision.tz_convert('Asia/Shanghai').date().isoformat()
    if day > core['cutoff']:
        raise ValueError('查询超出冻结范围')
    journal = FrozenReader(settings).file(core['field_journal'])
    with duckdb.connect() as con:
        ids = con.execute(
            'SELECT DISTINCT security_id FROM read_parquet(?) WHERE stock_code=? OR security_id=?',
            [str(scope), security, security],
        ).fetchall()
        if len(ids) != 1:
            raise ValueError('证券身份未知或有歧义')
        sid = ids[0][0]
        key = [sid, period, field, day]
        predicate = ' WHERE security_id=? AND report_period=? AND field=? AND disclosure_date<?'
        events = con.execute(
            'SELECT disclosure_date,action,status,value,source FROM read_parquet(?)'
            + predicate
            + ' ORDER BY disclosure_date',
            [str(journal), *key],
        ).fetchall()
        db = con.execute(
            'SELECT disclosure_date,source_type,supplier_version_id,version_id,document_sha256,'
            'pdf_page,source_url,original_amount,original_unit,display_step_cny,"column" AS filing_column,'
            'period_basis,scope,currency,pdf_received_at,evidence_read_at,reason,notice_resolution,'
            'notice_scope_page FROM read_parquet(?)'
            + predicate
            + ' ORDER BY disclosure_date,document_sha256,pdf_page',
            [str(checks), *key],
        )
        cols = [d[0] for d in db.description]
        evidence = {}
        for r in db.fetchall():
            evidence.setdefault(r[0], []).append(dict(zip(cols, r)))
    history = [
        dict(
            disclosure_date=d,
            usable_from=available_time(d).isoformat(),
            action=a,
            status=s,
            value=v,
            source=json.loads(p) if p else None,
            disclosures=evidence.get(d, []),
        )
        for d, a, s, v, p in events
    ]
    return dict(
        security_id=sid,
        report_period=period,
        field=field,
        decision_at=decision.isoformat(),
        status=history[-1]['status'] if history else 'no_known_field',
        history=history,
    )
