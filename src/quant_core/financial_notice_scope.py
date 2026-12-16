"""只解释已定位的更正提示。其他代码、期间、字段及同日其他文件继续逐一阻断。"""

from decimal import Decimal
import re
import unicodedata

import pandas as pd

from .config import within_root
from .financial_filing_subjects import read
from .infra.hashing import sha256
from .infra.artifacts import utc_now


def resolve_notices(settings, checks, files, policy):
    import fitz

    docs = {d['sha256']: d for d in files}

    def document(rule, digest):
        item = docs[digest]
        path = within_root(settings.warehouse, item['file'])
        if (item['symbol'], item['announced_on'], sha256(path)) != (rule['symbol'], rule['day'], digest):
            raise ValueError('更正说明的日期、原件或证券有误')
        return item, path

    def compact(text):
        return ''.join(unicodedata.normalize('NFKC', text).split())

    def guard(rule, digest):
        mask = (
            checks.stock_code.eq(rule['symbol'])
            & checks.disclosure_date.eq(rule['day'])
            & checks.report_period.eq(rule['quarter'])
            & checks.field.eq(rule['field'])
            & checks.document_sha256.eq(digest)
            & checks.reason.eq('unresolved_correction_notice')
        )
        if mask.sum() != 1:
            raise ValueError('更正提示键不唯一')
        return mask

    rule = policy['excluded_period']
    for notice in rule['notices']:
        digest = notice['sha256']
        _, path = document(rule, digest)
        with fitz.open(path) as pdf:
            if compact(notice['scope_text']) not in compact(pdf[notice['page'] - 1].get_text()):
                raise ValueError('更正范围原文未重现')
        mask = guard(rule, digest)
        checks.loc[mask, 'notice_resolution'] = rule['supporting_filing']
        checks.loc[mask, 'notice_scope_page'] = notice['page']

    rule = policy['confirmed_notice_cell']
    digest = rule['sha256']
    item, path = document(rule, digest)
    mask = guard(rule, digest)
    prior = checks.loc[
        checks.document_sha256.eq(rule['supporting_filing'])
        & checks.field.eq(rule['field'])
        & checks.report_period.eq(rule['quarter'])
        & checks.stock_code.eq(rule['symbol'])
        & checks.admission_class.eq('B')
        & checks.disclosure_date.lt(rule['day'])
    ]
    if len(prior) != 1:
        raise ValueError('更正后的原报表没有唯一可核对的旧事实')
    row = prior.iloc[0].to_dict()
    with fitz.open(path) as pdf:
        if compact(rule['scope_text']) not in compact(pdf[rule['scope_page'] - 1].get_text()):
            raise ValueError('更正附件合并范围或列头不符')
        text = compact(pdf[rule['value_page'] - 1].get_text())
        values = re.findall(r'五、净利润[（(]净亏损以[“"]-+[”"]号填列[）)](-?[\d,]+\.\d{2})', text)
    if len(values) != 1 or Decimal(values[0].replace(',', '')) != Decimal(str(row['amount_cny'])):
        raise ValueError('更正附件同期间金额与更正版不同')
    receipt = path.with_suffix('.json')
    received = read(receipt) if receipt.exists() else {}
    if received and (received['sha256'] != digest or received['url'].lower() != item['url'].lower()):
        raise ValueError('更正附件的取得收据不符')
    checks.loc[mask, 'notice_resolution'] = digest
    checks.loc[mask, 'notice_scope_page'] = rule['scope_page']
    row.update(
        document_sha256=digest,
        source_url=item['url'],
        pdf_page=rule['value_page'],
        disclosure_date=rule['day'],
        version_id='filing-' + digest + '-' + rule['field'],
        source_type='official_filing',
        supplier_version_id=None,
        native_amount=None,
        discrepancy=None,
        original_amount=values[0].replace(',', ''),
        document_kind='correction_attachment',
        reason='official_confirmation_in_correction_attachment',
        v2_reason=None,
        v2_admission=None,
        pdf_received_at=received.get('received_at'),
        evidence_read_at=utc_now(),
        issuer_check='named_issuer_and_audited_corrected_report',
        signed_audit_cell=True,
    )
    return pd.concat([checks, pd.DataFrame([row])], ignore_index=True)
