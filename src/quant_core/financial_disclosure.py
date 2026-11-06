"""独立提取具名合并报表的当期/比较列。只接受可定位的列头、单位和金额。"""
from collections import defaultdict
import re
import unicodedata

from .financial_fields import STATEMENTS

LABELS = {standard: label.split('（')[0] for fields in STATEMENTS.values() for standard, _, label in fields}
LABELS.update(net_profit='净利润', parent_profit='归属于母公司股东的净利润|归属于母公司所有者的净利润',
    total_assets='资产总计', total_liabilities='负债合计', total_equity='所有者权益合计|股东权益合计|所有者权益\\(或股东权益\\)合计',
    parent_equity='归属于母公司所有者权益(?:\\(或股东权益\\))?合计|归属于母公司股东权益合计',
    operating_cashflow='经营活动产生的现金流量净额', investing_cashflow='投资活动(?:产生|使用)的现金流量净额',
    financing_cashflow='筹资活动(?:产生|使用)的现金流量净额', current_assets='流动资产合计',
    current_liabilities='流动负债合计', cash_equivalents_change='现金及现金等价物净增加额',
    cash_from_sales='销售商品、提供劳务收到的现金', capex_paid='购建固定资产、无形资产和其他长期资产支付的现金')
HEADING = re.compile(r'^(?:[0-9一二三四五六七八九()、.]+)?(合并|母公司|公司|本行)?(?:年初[至到]报告期末)?'
                     r'(资产负债表|利润表|现金流量表|股东权益变动表|所有者权益变动表)(?:\(续\))?$')
TABLE = {'资产负债表': 'balance', '利润表': 'income', '现金流量表': 'cashflow'}
# 只认行末完整两列（银行季报的单季/累计四列另核表头）。空格占位和缺一列的行不推断。
AMOUNT = r'(?:\(-?\d[\d,]*(?:\.\d+)?\)|-?\d[\d,]*(?:\.\d+)?)'
VALUES = re.compile(r'(?<!\S)(' + AMOUNT + r'(?:\s{2,}' + AMOUNT + r'){1,3})\s*$')
PREFIX = re.compile(r'^([一二三四五六七八九十]+、|[12][.、]|其中:|减:|加:)+')


def compact(line):
    return ''.join(unicodedata.normalize('NFKC', line).split())


def read_statements(document, item):
    year, quarter = int(item['quarter'][:4]), int(item['quarter'][-1])
    pages = [page.get_text(sort=True).splitlines() for page in document]
    text = ''.join(compact(''.join(lines)) for lines in pages)
    rmb_basis = re.search(r'(?:人民币(?:元)?为(?:记账本位币|列报货币)|(?:记账本位币|列报货币)(?:为|是)人民币|'
                          r'(?:财务报表|金额|货币单位)[^。]{0,35}(?:人民币元|人民币列示))', text)
    cas = re.search(r'(?:遵循|按照|执行|根据)(?:了|中国|财政部(?:颁布|发布)的|《)*企业会计准则|'
                    r'按照中国会计准则编制的合并财务报表|'
                    r'财政部.{0,45}《企业会计准则解释第\d+号》.{0,140}公司.{0,28}执行该解释', text)
    heads = []
    for page, lines in enumerate(pages):
        for index, line in enumerate(lines):
            match = HEADING.fullmatch(compact(line))
            if match:
                heads.append((page, index, *match.groups()))
    results = defaultdict(list)
    for pos, (page, index, scope, name) in enumerate(heads):
        table = TABLE.get(name)
        if scope != '合并' or not table:
            continue
        stop = heads[pos + 1][:2] if pos + 1 < len(heads) else (len(pages), 0)
        lines = [(p, line) for p in range(page, min(page + 5, len(pages)))
                 for j, line in enumerate(pages[p]) if (page, index) < (p, j) < stop and line.strip()]
        header = compact(' '.join(s for _, s in lines[:12]))
        unit = re.search(r'单位[:：](?:人民币)?(百万元|万元|千元|元)', header)
        if (not unit or ('人民币' not in header and not rmb_basis)
                or re.search(r'币种:(?!人民币)', header) or '调整数' in header or '调整金额' in header):
            continue
        # 排除会计准则变更/期初调整附表，不能仅凭“合并资产负债表”标题。
        if table == 'balance':
            period_ok = (f'{year}年{quarter*3}月' in header and
                         ('期初余额' in header or f'{year-1}年12月' in header))
        else:
            period_ok = (f'{year}年度' in header and f'{year-1}年度' in header if quarter == 4 else
                         str(year) in header and str(year-1) in header and
                         (re.search(fr'1[-—至]{quarter*3}月', header) or
                          {1:'第一季度',2:'半年度',3:'前三季度'}[quarter] in header))
        if not period_ok:
            continue
        scale = {'元': 1, '千元': 1000, '万元': 10000, '百万元': 1000000}[unit[1]]
        four = table == 'income' and quarter == 3 and re.search(r'7[-—至]9月', header)
        for j, (p, line) in enumerate(lines):
            line = unicodedata.normalize('NFKC', line)
            match = VALUES.search(line)
            if not match:
                continue
            numbers = re.findall(AMOUNT, match[1])
            if (len(numbers)==3 and '附注' in header and re.fullmatch(r'\d{1,2}',numbers[0])
                    and f'{year-2}年' not in header):
                # 独立的附注编号列紧挨当期/比较金额，不能读成第三个财务期间。
                numbers = numbers[1:]
            if len(numbers) != (4 if four else 2):
                continue
            label = compact(line[:match.start()])
            # 多行项目名的数字可能排在项目名中间的独立一行。
            if not label and j:
                label = compact(lines[j-1][1])
                if j+1 < len(lines) and not re.search(r'\d', lines[j+1][1]):
                    label += compact(lines[j+1][1])
            label = PREFIX.sub('', label)
            for field, _, _ in STATEMENTS[table]:
                if not re.fullmatch('(?:' + LABELS[field] + r')(?:\((?:亏损|净亏损|损失|亏损总额).*|注释\d+|[七六五]、?\d+)?', label):
                    continue
                for prior, number in enumerate(numbers[-2:]):
                    value = float(number.replace(',', '').replace('(', '-').replace(')', '')) * scale
                    period = item['quarter'] if not prior else f"{year-1}q{4 if table == 'balance' else quarter}"
                    key = period, field
                    results[key].append(dict(stock_code=item['symbol'], report_period=period, field=field,
                        amount_cny=value, disclosure_date=item['announced_on'], original_unit=unit[1],
                        scope='consolidated', currency='CNY', statement=table, accounting_standard='PRC_CAS' if cas else 'unspecified',
                        period_basis='instant' if table=='balance' else 'ytd',
                        source_url=item['url'], document_sha256=item['sha256'], pdf_page=p+1, column='comparative' if prior else 'current'))
    # 重复或歧义行不自动择优。标明财报格式，毛利率只使用普通收入/成本格式。
    current_asset = (item['quarter'], 'current_assets') in results
    ordinary = current_asset and (item['quarter'], 'operating_cost') in results
    cover = compact(''.join(pages[0]))
    if re.search(r'银行股份有限公司|银行有限公司',cover):
        form = 'bank'
    elif re.search(r'保险(?:\(集团\))?股份有限公司',cover):
        form = 'insurance'
    elif '证券股份有限公司' in cover:
        form = 'securities'
    else:
        form = 'industrial_statement' if ordinary else 'unverified'
    output = [rows[0] | {'format': form}
              for rows in results.values() if len(rows) == 1]
    # 明确补充指标来自季度公告首页的“年初至报告期末”列，不能从三表净利润倒推。
    if item['url'].endswith('/1218110141.PDF'):
        if not all(v in cover for v in ('600519','单位:元','人民币','年初至报告期末','归属于上市公司股东')):
            raise ValueError('扣非指标原表头或单位变化')
        lines = [line for line in pages[0] if '的扣除非经常性损益' in compact(line)]
        if len(lines) != 1 or '的净利润' not in cover:
            raise ValueError('扣非指标原表行不唯一')
        amounts = re.findall(r'-?[\d,]+\.\d+', lines[0])
        if len(amounts) != 4:
            raise ValueError('扣非表的单季/同比/累计/同比列变化')
        output.append(dict(stock_code=item['symbol'],report_period=item['quarter'],field='adjusted_parent_profit',
            amount_cny=float(amounts[2].replace(',','')),disclosure_date=item['announced_on'],original_unit='元',
            scope='consolidated',currency='CNY',statement='supplement',accounting_standard='unspecified',
            period_basis='ytd',source_url=item['url'],document_sha256=item['sha256'],pdf_page=1,column='current',
            format='industrial_statement'))
    return output


def quarterly_control(document, item):
    """独立单季对照表，只用于事后验算，不作为历史输入。"""
    if not item['url'].endswith('/1219506510.PDF'):
        return []
    lines = [l for l in document[5].get_text(sort=True).splitlines() if l.strip()]
    start = next(i for i,l in enumerate(lines) if '2023年分季度主要财务数据' in compact(l))
    end = next(i for i,l in enumerate(lines[start:],start) if '季度数据与已披露' in compact(l))
    rows = lines[start:end]
    if not all(k in compact(''.join(rows)) for k in ('单位:元','人民币','第一季度','第四季度')):
        raise ValueError('分季度复算对照的范围或单位不符')
    result = []
    for i, line in enumerate(rows):
        match = VALUES.search(line)
        if not match:
            continue
        name = compact(line[:match.start()]) or (compact(rows[i-1])+compact(rows[i+1]) if 0<i<len(rows)-1 else '')
        field = {'营业收入':'revenue','经营活动产生的现金流量净额':'operating_cashflow'}.get(name)
        amounts = re.findall(AMOUNT,match[1])
        if field and len(amounts)==4:
            for quarter, amount in enumerate(amounts,1):
                result.append(dict(field=field,quarter=f'2023q{quarter}',amount_cny=float(amount.replace(',','')),
                    stock_code=item['symbol'],announcement=item['announced_on'],pdf_page=6,document_sha256=item['sha256']))
    if len(result) != 8:
        raise ValueError('独立单季对照的项目或列数变化')
    return result
