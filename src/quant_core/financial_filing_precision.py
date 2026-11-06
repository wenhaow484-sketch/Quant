"""按原印刷金额的末位判断换单位重列。展示精度单独留证，不给历史金额补小数。"""

from collections import defaultdict
from decimal import Decimal
import re
import unicodedata

from .config import within_root
from .lake import sha256

UNITS = {'元': 1, '千元': 1000, '万元': 10000, '百万元': 1000000}
NUMBER = re.compile(r'(?<![\d.,])(?:\(-?\d[\d,]*(?:\.\d+)?\)|-?\d[\d,]*(?:\.\d+)?)(?![\d.,])')


def printed_precision(settings, checks, files):
    import fitz

    docs = {d['sha256']: d for d in files}
    checks['display_step_cny'] = None
    for digest, rows in checks.loc[checks.admission_class.eq('B')].groupby('document_sha256'):
        path = within_root(settings.warehouse, docs[digest]['file'])
        if sha256(path) != digest:
            raise ValueError('金额精度所用原件哈希不符')
        with fitz.open(path) as pdf:
            for page, group in rows.groupby('pdf_page'):
                text = unicodedata.normalize('NFKC', pdf[int(page) - 1].get_text()).replace('−', '-')
                printed = defaultdict(set)
                for token in NUMBER.findall(text):
                    token = token.replace(',', '')
                    if token.startswith('('):
                        token = '-' + token[1:-1].lstrip('-')
                    value = Decimal(token)
                    printed[value].add(value.as_tuple().exponent)
                for row in group.itertuples():
                    value = Decimal(row.original_amount)
                    exponents = printed.get(value, set())
                    # 同一页有多个相同数、印刷末位不同，无法唯一还原这格的精度。
                    if len(exponents) == 1:
                        exponent = next(iter(exponents))
                        step = Decimal(1).scaleb(exponent)
                        checks.at[row.Index, 'display_step_cny'] = str(step * UNITS[row.original_unit])
                        checks.at[row.Index, 'original_amount'] = str(value.quantize(step))
    return checks


def amount_relation(old_value, old, value, source):
    delta = abs(Decimal(str(value)) - Decimal(str(old_value)))
    if not delta:
        return 'equal'
    if delta > max(UNITS[old['original_unit']], UNITS[source['original_unit']]) / Decimal(2):
        return 'different'
    steps = [p.get('display_step_cny') for p in (old, source)]
    if any(s is None for s in steps):
        return 'unknown_precision'
    previous, current = map(Decimal, steps)
    if previous == current or delta > max(previous, current) / 2:
        return 'different'
    if delta == max(previous, current) / 2:
        return 'unknown_precision'
    return 'coarser_confirmation' if current > previous else 'precision_refinement'
