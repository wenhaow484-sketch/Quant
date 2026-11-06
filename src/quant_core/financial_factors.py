"""按披露逐期归并的财务状态。先处理可用事件，再确定报告期和计算所需历史。"""

from datetime import timedelta
import json
import math

import pandas as pd

from .financial_fields import NATIVE, STATEMENTS

VERSION = 'consolidated-financial-v1'
MAX_REPORT_AGE = 183
FACTORS = {
    'net_profit_to_assets_ttm': ('资产盈利能力', 'net_profit TTM / mean(total_assets[q], total_assets[q-4])'),
    'operating_cash_to_assets_ttm': (
        '经营获现能力',
        'operating_cashflow TTM / mean(total_assets[q], total_assets[q-4])',
    ),
    'parent_roe_ttm': ('归母权益回报率', 'parent_profit TTM / mean(parent_equity[q], parent_equity[q-4])'),
    'revenue_growth_ttm': ('营业收入TTM同比', 'revenue TTM[q] / revenue TTM[q-4] - 1'),
    'gross_margin_ttm': ('营业毛利率TTM', '(revenue TTM - operating_cost TTM) / revenue TTM'),
    'liabilities_to_assets': ('资产负债率', 'total_liabilities[q] / total_assets[q]'),
}
REQUIRED = (
    'net_profit',
    'operating_cashflow',
    'total_assets',
    'parent_profit',
    'parent_equity',
    'revenue',
    'operating_cost',
    'total_liabilities',
)
TABLE_FIELDS = {field: [x[0] for x in fields] for fields in STATEMENTS.values() for field, _, _ in fields}
FLOW_FIELDS = {f[0] for t in ('income', 'cashflow') for f in STATEMENTS[t]}


def available_time(announced, precision='date', *, evidence_class='B', received_at=None):
    stamp = pd.Timestamp(announced)
    if precision == 'date':
        stamp = pd.Timestamp(stamp.date() + timedelta(days=1), tz='Asia/Shanghai')
    elif precision != 'timestamp' or stamp.tzinfo is None:
        raise ValueError('精确披露时间必须有时区')
    if evidence_class == 'B':
        return stamp
    if evidence_class == 'A' and received_at is not None and pd.Timestamp(received_at).tzinfo is not None:
        return max(stamp, pd.Timestamp(received_at))
    raise ValueError('缺少真实接收证据或超出历史用途')


class Missing(ValueError):
    pass


def positive(value, name):
    if value <= 0:
        raise Missing(('zero_' if value == 0 else 'negative_') + name)
    return value


class FinancialState:
    def __init__(self, fields=REQUIRED):
        self.periods = {}
        self.disclosures = {}
        self.formats = {}
        self.fields = fields

    def apply(self, period, rows, verified):
        """同一个可用时刻/证券/期的所有内容同时处理；从不按供应商返回行序打破冲突。"""
        q = pd.Period(period, freq='Q')
        fields = self.periods.setdefault(q, {})
        self.disclosures[q] = pd.Timestamp(rows[0].announced_on)
        forms = {
            verified[(r.version_id, f)]['format']
            for r in rows
            for f in self.fields
            if (r.version_id, f) in verified and 'format' in verified[(r.version_id, f)]
        }
        if forms:
            self.formats[q] = next(iter(forms)) if len(forms) == 1 else 'unverified'
        for field in self.fields:
            values = {None if pd.isna(getattr(row, field)) else getattr(row, field) for row in rows}
            if len(values) > 1:
                fields[field] = 'same_day_field_conflict'
                continue
            proofs = [
                verified[(row.version_id, field)] for row in rows if (row.version_id, field) in verified
            ]
            if any('block_reason' in proof for proof in proofs):
                fields[field] = 'independent_check_failed'
                continue
            value = values.pop()
            if value is None:
                # 比较资产负债表常单独重发。没有任何该张流量表的行，不撤回原来的已知流量。
                partial = all(
                    row.if_adjusted == 1 and all(pd.isna(getattr(row, k)) for k in TABLE_FIELDS[field])
                    for row in rows
                )
                if not partial or field not in fields:
                    fields[field] = 'field_missing'
                continue
            if field in ('total_assets', 'total_liabilities', 'parent_equity', 'total_equity') and any(
                row.balance_check == 'fail' for row in rows
            ):
                fields[field] = 'balance_identity_failed'
                continue
            if proofs:
                proof = min(proofs, key=lambda x: (x['document_sha256'], x['version_id']))
                fields[field] = (value, proof)
            elif not isinstance(fields.get(field), tuple) or fields[field][0] != value:
                fields[field] = 'unverified_version'
            # 同值再刊仅保留原来已核准的值和原披露日期；不刷新证据年龄。

    def cell(self, field, q, used):
        if q not in self.periods:
            raise Missing('missing_history_' + str(q).lower())
        fact = self.periods[q].get(field, 'field_missing')
        if isinstance(fact, str):
            raise Missing(fact + '_' + field)
        value, source = fact
        used[(field, str(q))] = source
        return value

    def missing_version(self, period, day, fields, reason='missing_supplier_disclosure_version'):
        q = pd.Period(period, freq='Q')
        self.disclosures[q] = pd.Timestamp(day)
        current = self.periods.setdefault(q, {})
        for field in fields:
            current[field] = reason

    def ttm(self, field, q, used):
        # 流量只按累计公式；当前为全年时不再依赖上一年。
        if field not in FLOW_FIELDS:
            raise ValueError('TTM仅支持累计流量')
        current = self.cell(field, q, used)
        if q.quarter == 4:
            return current
        annual = self.cell(field, q - q.quarter, used)
        comparable = self.cell(field, q - 4, used)
        return annual + current - comparable

    def single_quarter(self, field, q):
        if field not in FLOW_FIELDS:
            raise ValueError('单季转换仅支持累计流量')
        used = {}
        v = self.cell(field, q, used)
        value = v if q.quarter == 1 else v - self.cell(field, q - 1, used)
        check_comparable(used)
        return value

    def mean_balance(self, field, q, used):
        ends = [positive(self.cell(field, period, used), field) for period in (q, q - 4)]
        return sum(ends) / 2

    def calculate(self, factor, q, used):
        if factor == 'net_profit_to_assets_ttm':
            return self.ttm('net_profit', q, used) / self.mean_balance('total_assets', q, used)
        if factor == 'operating_cash_to_assets_ttm':
            return self.ttm('operating_cashflow', q, used) / self.mean_balance('total_assets', q, used)
        if factor == 'parent_roe_ttm':
            return self.ttm('parent_profit', q, used) / self.mean_balance('parent_equity', q, used)
        if factor == 'revenue_growth_ttm':
            current = self.ttm('revenue', q, used)
            if current < 0:
                raise Missing('negative_current_revenue')
            return current / positive(self.ttm('revenue', q - 4, used), 'prior_revenue') - 1
        if factor == 'gross_margin_ttm':
            if self.formats.get(q) in ('bank', 'insurance', 'securities'):
                raise Missing('not_applicable_financial_statement')
            self.cell('revenue', q, used)
            if used[('revenue', str(q))]['format'] != 'industrial_statement':
                raise Missing('statement_format_unverified')
            revenue = positive(self.ttm('revenue', q, used), 'revenue')
            cost = self.ttm('operating_cost', q, used)
            if any(v['format'] != 'industrial_statement' for v in used.values()):
                raise Missing('incomparable_statement_format')
            return (revenue - cost) / revenue
        if factor == 'liabilities_to_assets':
            return self.cell('total_liabilities', q, used) / positive(
                self.cell('total_assets', q, used), 'total_assets'
            )
        raise ValueError('未知财务因子')

    def snapshot(self):
        q = max(self.periods)
        result = dict(
            report_period=str(q).lower(),
            report_end=q.end_time.normalize(),
            report_disclosed_on=self.disclosures[q],
        )
        for field in ('net_profit','operating_cashflow','total_assets'):
            result[field+'_current_verified'] = isinstance(self.periods[q].get(field),tuple)
        for factor in FACTORS:
            used = {}
            try:
                value = self.calculate(factor, q, used)
                check_comparable(used)
                if not math.isfinite(value):
                    raise Missing('nonfinite_factor')
                status = 'valid'
            except Missing as exc:
                value, status = None, str(exc)
            result[factor], result[factor + '_status'] = value, status
            result[factor + '_sources'] = json.dumps(
                list(used.values()), separators=(',', ':'), sort_keys=True
            )
            result[factor + '_last_disclosure'] = max(
                (pd.Timestamp(p['disclosure_date']) for p in used.values()), default=None
            )
        try:
            used = {}
            current, previous = self.ttm('net_profit', q, used), self.ttm('net_profit', q - 4, used)
            check_comparable(used)
            if previous < 0 and current > 0:
                state = 'turnaround'
            elif previous >= 0 and current < 0:
                state = 'turned_to_loss'
            else:
                state = 'loss' if current < 0 else 'break_even' if current == 0 else 'profitable'
        except Missing:
            state = 'comparable_profit_unavailable'
        result['profit_transition'] = state
        return result


def check_comparable(used):
    if any(p['currency'] != 'CNY' or p['scope'] != 'consolidated' for p in used.values()):
        raise Missing('incomparable_accounting_scope')
    docs = {p['document_sha256'] for p in used.values()}
    # 同一报告的明确比较列或多个已核实采用同一准则的合并报表。
    if len(docs) > 1 and any(p['accounting_standard'] != 'PRC_CAS' for p in used.values()):
        raise Missing('cross_filing_accounting_basis_unverified')


def proof_lookup(checks):
    def priority(proof):
        return (
            proof['accounting_standard'] != 'PRC_CAS',
            proof['format'] == 'unverified',
            bool(proof.get('prior_basis_document')),
            proof['document_sha256'],
            proof['pdf_page'],
        )

    proofs = {}
    admitted = checks.loc[checks.admission_class.eq('B'), ['version_id', 'field']]
    positive_keys = set(admitted.itertuples(index=False, name=None))
    for fact in checks.to_dict('records'):
        if pd.isna(fact['version_id']):
            continue
        key = (fact['version_id'], fact['field'])
        if fact['admission_class'] != 'B':
            # 另一本原件少了恒等式对照项，不推翻相同版本已有的独立完整证据；金额冲突始终阻断。
            missing_support = fact['reason'] in (
                'independent_balance_components_missing', 'opening_comparison_period_unconfirmed'
            )
            if missing_support and key in positive_keys:
                continue
            proofs[key] = {'block_reason': fact['reason']}
            continue
        if 'block_reason' in proofs.get(key, {}):
            continue
        proof = {
            k: fact[k]
            for k in (
                'version_id',
                'field',
                'report_period',
                'format',
                'disclosure_date',
                'document_sha256',
                'pdf_page',
                'scope',
                'currency',
                'accounting_standard',
                'period_basis',
            )
        }
        for k in ('prior_basis_document', 'prior_basis_disclosure', 'basis_confirmation', 'currency_confirmation'):
            if k in fact and pd.notna(fact[k]):
                proof[k] = fact[k]
        current = proofs.get(key)
        if current is None or priority(proof) < priority(current):
            proofs[key] = proof
    return proofs


def disclosed_states(history, checks, *, fields=REQUIRED, proofs=None):
    """单证券时序；原公告已有而供应商缺版时，相关旧值停止沿用。"""
    if proofs is None:
        proofs = proof_lookup(checks)
    groups = dict(iter(history.groupby('announced_on', sort=False)))
    missing = checks.loc[checks.reason.isin(['no_supplier_disclosure_version','unresolved_correction_notice'])].copy()
    missing['day'] = pd.to_datetime(missing.disclosure_date)
    gaps = dict(iter(missing.groupby('day', sort=False)))
    state = FinancialState(fields=fields)
    for day in sorted(set(groups) | set(gaps)):
        batch = groups.get(day)
        if batch is not None:
            for period, group in batch.groupby('report_period', sort=False):
                state.apply(period, list(group.itertuples(index=False)), proofs)
        if day in gaps:
            for (period, reason), group in gaps[day].groupby(['report_period','reason']):
                state.missing_version(period,day,group.field,'missing_supplier_disclosure_version'
                                      if reason=='no_supplier_disclosure_version' else reason)
        yield day, state


def event_stream(archive, checks):
    proofs = proof_lookup(checks)
    events = []
    for security, history in archive.groupby('security_id', sort=True):
        evidence = checks.loc[checks.security_id.eq(security)]
        admitted_dates = evidence.loc[evidence.admission_class.eq('B'), 'disclosure_date']
        if admitted_dates.empty:
            continue
        first_admitted = pd.Timestamp(admitted_dates.min())
        for day, state in disclosed_states(history, evidence, proofs=proofs):
            # 首次核准前仍归并公司历史，但未来首次入选不能在过去制造事件、状态或报表年龄。
            if day >= first_admitted:
                events.append(dict(security_id=security, usable_from=available_time(day), **state.snapshot()))
    return pd.DataFrame(events)
