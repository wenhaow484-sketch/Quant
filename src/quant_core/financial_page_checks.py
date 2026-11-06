"""第二种PDF文本引擎从有标签的原表行复核一、二、三季报的跨年组成项。"""

from functools import lru_cache
import json
import math
import re
import shutil
import subprocess
import unicodedata

from .config import within_root
from .lake import sha256

SAMPLE_CODES = ('000099.SZ', '000001.SZ', '600519.SH')
SAMPLE_PERIODS = ('2023q1', '2023q2', '2023q3')
NAMES = {
    'net_profit': '净利润',
    'operating_cashflow': '经营活动产生的现金流量净额',
    'total_assets': '资产总计',
}
HEADINGS = {'net_profit': '利润表', 'operating_cashflow': '现金流量表', 'total_assets': '资产负债表'}
SCALE = {'元': 1, '千元': 1000, '万元': 10000, '百万元': 1000000}
AMOUNT = r'(?:\(\s*[\d,]+(?:\.\d+)?\s*\)|-?[\d,]+(?:\.\d+)?)'


def page_column(section, table, field, filing_period, version_period, column, width):
    """独立从原页列头定位目标期间。行数与可读的列数必须一致。"""
    head = re.split('流动资产|一、|货币资金', section.split('项目', 1)[-1], maxsplit=1)[0]
    year, quarter = int(filing_period[:4]), int(filing_period[-1])
    if field == 'total_assets':
        dates = re.findall(r'(20\d{2})年(\d{1,2})月(\d{1,2})日', head)
        if len(dates) == width:
            target_year, target_q = int(version_period[:4]), int(version_period[-1])
            target = (target_year, 3 * target_q, (31, 30, 30, 31)[target_q - 1])
            keys = [tuple(map(int, d)) for d in dates]
            return keys.index(target) if keys.count(target) == 1 else None
        if column == 'current' and version_period == filing_period:
            roles = re.findall('期末余额|年初余额|期初余额|上年年末余额', head)
            if len(roles) == width and roles.count('期末余额') == 1:
                return roles.index('期末余额')
        return None
    months = re.findall(r'(20\d{2})年(\d{1,2})[-—至](\d{1,2})月', head)
    if len(months) == width:
        target = (int(version_period[:4]), 1, quarter * 3)
        keys = [tuple(map(int, m)) for m in months]
        return keys.index(target) if keys.count(target) == 1 else None
    if width != 2:
        return None
    before_rows = re.split('一、|营业总收入|利息收入', section, maxsplit=1)[0]
    paired = re.search(r'(20\d{2})年前三季度(20\d{2})年前三季度', before_rows) if quarter == 3 else None
    months = ('三', '六', '九', '十二')[quarter - 1]
    if not paired and re.search(fr'截至{year}年0?{3*quarter}月(?:30|31)日止{months}个月期间', before_rows):
        paired = re.search(r'本集团(?:附注[一二三四五六七八九十]*)?(20\d{2})年(20\d{2})年', before_rows)
    if paired and set(paired.groups()) == {str(year), str(year - 1)}:
        return paired.groups().index(version_period[:4]) if version_period[:4] in paired.groups() else None
    years = re.findall(r'(20\d{2})年(?:度|半年度)', head)
    if len(years) == width and years.count(version_period[:4]) == 1:
        return years.index(version_period[:4])
    roles = re.findall('本期发生额|上期发生额|本期金额|上期金额', head)
    target = year if column == 'current' else year - 1
    if (quarter != 3 or '年初' in table) and int(version_period[:4]) == target and len(roles) == width:
        desired = [
            i for i, label in enumerate(roles) if label.startswith('本' if column == 'current' else '上')
        ]
        return desired[0] if len(desired) == 1 else None
    return None


def page_sample(settings, manifest, events, checks, ratio):
    command = shutil.which('pdftotext')
    engine = 'poppler-pdftotext'
    if not command:
        try:
            import pdfplumber
        except ImportError:
            return dict(status='blocked_missing_independent_pdf_engine', results=[])
        engine = 'pdfplumber-' + pdfplumber.__version__
    docs = {d['sha256']: within_root(settings.warehouse, d['file']) for d in manifest['files']}
    periods = {(d['sha256'], d['url']): d['quarter'] for d in manifest['files']}
    facts = {
        (c.version_id, c.field, c.document_sha256, c.pdf_page): c
        for c in checks.itertuples()
        if c.admission_class == 'B'
    }
    symbols = dict(
        checks.loc[checks.stock_code.isin(SAMPLE_CODES), ['stock_code', 'security_id']]
        .drop_duplicates()
        .itertuples(index=False, name=None)
    )

    @lru_cache(maxsize=None)
    def plumber_page(digest, p):
        with pdfplumber.open(docs[digest], pages=[p]) as document:
            return (document.pages[0].extract_text(layout=True) or '') + '\n'

    @lru_cache(maxsize=None)
    def pages(digest, lo, hi):
        if not command:
            return unicodedata.normalize('NFKC', ''.join(plumber_page(digest, p) for p in range(lo, hi + 1)))
        proc = subprocess.run(
            [command, '-layout', '-enc', 'UTF-8', '-f', str(lo), '-l', str(hi), str(docs[digest]), '-'],
            capture_output=True,
            timeout=40,
            check=True,
        )
        return unicodedata.normalize('NFKC', proc.stdout.decode('utf8'))

    @lru_cache(maxsize=None)
    def direct(key):
        c = facts[key]
        p = int(c.pdf_page)
        body = pages(c.document_sha256, p, p)
        field = c.field
        lines = body.splitlines()
        candidates = []
        for i, line in enumerate(lines):
            money = re.search(r'(?<!\S)(' + AMOUNT + r'(?:\s+' + AMOUNT + r'){1,3})\s*$', line)
            if not money:
                continue
            label = ''.join(line[: money.start()].split())
            if not label and i:
                label = ''.join(lines[i - 1].split())
            label = re.sub('^[一二三四五六七八九十]+、', '', label)
            if not re.fullmatch(re.escape(NAMES[field]) + r'(?:\((?:净亏损|亏损).*|注释\d+)?', label):
                continue
            amounts = re.findall(AMOUNT, money[1])
            candidates.append((i, amounts))
        if len(candidates) != 1:
            return None, 'labelled_row_unresolved'
        index, nums = candidates[0]
        preceding = pages(c.document_sha256, max(1, p - 4), p - 1) if p > 1 else ''
        header = ''.join((preceding + '\n'.join(lines[:index])).split())
        table = HEADINGS[field]
        matches = list(re.finditer(r'(?:合并|母公司|本行)(?:年初[到至]报告期末)?' + table, header))
        if not matches or not matches[-1][0].startswith('合并'):
            return None, 'consolidated_header_unresolved'
        section = header[matches[-1].end() :][:550]
        unit = re.search(r'单位(?:[:：]|均为|为)(?:人民币)?(百万元|万元|千元|元)', section)
        if not unit or unit[1] != c.original_unit:
            return None, 'unit_unresolved'
        if len(nums) == 3 and '附注' in section and re.fullmatch(r'\d{1,2}', nums[0]):
            nums = nums[1:]
        position = page_column(
            section, matches[-1][0], field, periods[c.document_sha256, c.source_url], c.report_period, c.column, len(nums)
        )
        if position is None:
            return None, 'period_columns_unresolved'
        value = float(nums[position].replace(',', '').replace('(', '-').replace(')', '')) * SCALE[unit[1]]
        if abs(value - c.amount_cny) > 0.011:
            raise ValueError('独立PDF引擎定位到的同名行与核准金额不同')
        return value, 'matched'

    results = []
    for code in SAMPLE_CODES:
        subset = events.loc[events.security_id.eq(symbols.get(code))].sort_values('usable_from')
        for q in SAMPLE_PERIODS:
            for f in ('net_profit_to_assets_ttm', 'operating_cash_to_assets_ttm'):
                selected = subset.loc[subset.report_period.eq(q) & subset[f].notna()]
                record = dict(code=code, period=q, factor=f)
                if selected.empty:
                    results.append(record | dict(status='no_valid_event'))
                    continue
                actual = selected.iloc[0]
                origins = json.loads(actual[f + '_sources'])
                values = {}
                reads = []
                for src in origins:
                    key = src['version_id'], src['field'], src['document_sha256'], src['pdf_page']
                    val, why = direct(key)
                    reads.append(
                        dict(
                            field=src['field'],
                            period=src['report_period'],
                            sha256=key[2],
                            page=key[3],
                            status=why,
                        )
                    )
                    if val is not None:
                        values[key] = val
                complete = len(values) == len(origins)
                if complete and not math.isclose(
                    ratio(f, q, origins, values), actual[f], rel_tol=1e-10, abs_tol=1e-10
                ):
                    raise ValueError('第二引擎逐行重算与时点因子不符')
                results.append(
                    record | dict(status='matched' if complete else 'partial_page_evidence', components=reads)
                )
    return dict(
        status='executed',
        engine=engine,
        selection='first valid event within each fixed issuer/quarter/factor',
        implementation=sha256(__file__),
        results=results,
    )
