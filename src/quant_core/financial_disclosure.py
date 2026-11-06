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


def value_columns(header, year, quarter, table, four):
    """返回当期/比较列位置；先判断列头顺序，再取金额。"""
    # 跨页时正文中会再次出现“公司20xx年报告全文”。列顺序只能从第一行科目之前取证。
    head = re.split(r'一[、.]|流动资产|非流动资产|货币资金|营业总收入|营业收入|销售商品',
                    header.split('项目', 1)[-1], maxsplit=1)[0]
    if four:
        cols=re.findall(r'(20\d{2})年[^年月]{0,8}?([17])[-—–至到]9月',head)[-4:]
        keys=[(str(year),'1'),(str(year-1),'1'),(str(year),'7'),(str(year-1),'7')]
        return (cols.index(keys[0]),cols.index(keys[1])) if len(cols)==4 and set(cols)==set(keys) else None
    if table=='balance':
        current=re.search(fr'{year}年0?{quarter*3}月(?:30|31)日|期末余额',head)
        prior=re.search(fr'{year-1}年12月31日|{year}年0?1月0?1日|(?:期初|年初)余额',head)
    else:
        current=re.search(r'本期发生额|本期金额|本年累计',head)
        prior=re.search(r'上期发生额|上期金额|上年同期累计',head)
        if not (current and prior):
            # 没有角色名称时，年份必须在列头内唯一构成一对。
            dates=re.findall(fr'(?:{year}|{year-1})(?=年)',head)
            if len(dates)==2 and set(dates)=={str(year),str(year-1)}:
                return (0,1) if dates[0]==str(year) else (1,0)
            return None
    if current and prior:
        return (0,1) if current.start()<prior.start() else (1,0)
    return None


def paired_period_row(lines, year):
    """有些排版把两年份放在“项目”上一行。只取真实表头中同时出现两个年份的列行。"""
    rows = []
    for _, raw in lines[:12]:
        line = compact(raw)
        if re.match(r'一[、.]|(?:非)?流动资产[:：]|货币资金|营业总收入|利息收入|销售商品', line):
            break
        dates = re.findall(r'(20\d{2})(?=年)', line)
        if len(dates) == 2 and set(dates) == {str(year), str(year - 1)}:
            # 排除正文句子及页眉，用同一行的列报标签佐证左右顺序。
            cleaned = re.sub(r'^(?:项目|附注[一二三四五六七八九十]*)+', '', line)
            label = r'20\d{2}年(?:前三季度|第一季度|半年度|度|\d{1,2}月\d{1,2}日|1[-—–至到]\d{1,2}月)?'
            if re.fullmatch(fr'(?:{label}){{2}}', cleaned):
                rows.append(cleaned)
    return rows[0] if len(set(rows)) == 1 else None


def read_statements(document, item, *, core_fields=None, diagnostics=None):
    year, quarter = int(item['quarter'][:4]), int(item['quarter'][-1])
    expanded = core_fields is not None
    if expanded:
        # 全文搜编制基础，只对报表及相邻续页做保留列位置的版面排序。
        plain = [page.get_text() for page in document]
        text = ''.join(compact(p) for p in plain)
        table_pages = {0}
        for p, body in enumerate(plain):
            if any(HEADING.fullmatch(compact(line)) for line in body.splitlines() if len(line)<45):
                table_pages.update(range(p,min(p+5,len(plain))))
        pages = [document[i].get_text(sort=True).splitlines() if i in table_pages else [] for i in range(len(plain))]
    else:
        pages = [page.get_text(sort=True).splitlines() for page in document]
        text = ''.join(compact(''.join(lines)) for lines in pages)
    rmb_basis = re.search(r'(?:人民币(?:元)?为(?:记账本位币|列报货币)|(?:记账本位币|列报货币)(?:为|是)人民币|'
                          r'(?:财务报表|金额|货币单位)[^。]{0,35}(?:人民币元|人民币列示))', text)
    cas = re.search(r'(?:遵循|按照|执行|根据)(?:了|中国|财政部(?:颁布|发布)的|《)*企业会计准则|'
                    r'按照中国会计准则编制的合并财务报表|'
                    r'财政部.{0,45}《企业会计准则解释第\d+号》.{0,140}公司.{0,28}执行该解释', text)
    if expanded:
        # 在法定季报中同时要求具名企业、当期、明确的新会计准则模板及后来可复核的本企业编制基础。
        quarter_name={1:'一',2:'半',3:'三',4:'年'}[quarter]
        signed_form = (quarter in (1,3) and item['symbol'][:6] in text[:3500] and
                       re.search(fr'{year}年?第?{quarter_name}季度报告',text[:1800]))
        domestic_form = bool(signed_form and re.search(r'首次执行(?:新会计准则|新金融工具准则|新收入准则|新租赁准则|新准则)|'
                   r'首次执行企业会计准则|是否需(?:要)?追溯调整或重述以前年度会计数据|'
                   r'保证季度报告中财务信息的真实、准确、完整',text))
        alternative = bool(re.search(r'本(?:合并)?财务报表(?:乃|系|是)?(?:根据|按照)(?:国际|香港)财务报告准则',text))
        diagnostics.update(explicit_cas=bool(cas), explicit_cny=bool(rmb_basis), domestic_quarter_template=domestic_form and not alternative,
                           alternative_basis=alternative, rejected_headers=[], recognized_tables=[])
    heads = []
    for page, lines in enumerate(pages):
        for index, line in enumerate(lines):
            match = HEADING.fullmatch(compact(line))
            if match:
                if expanded and heads and heads[-1][0] == page and heads[-1][2:] == match.groups():
                    previous = heads[-1][1]
                    if not any(x.strip() for x in lines[previous+1:index]):
                        # 同表有编号的累计标题后还可能重复一个通用标题，两者属于同一张表。
                        continue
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
        pair = paired_period_row(lines, year) if expanded else None
        unit = re.search((r'单位(?:[:：]|均为|为)(?:人民币)?' if expanded else r'单位[:：](?:人民币)?')+
                         r'(百万元|万元|千元|元)', header)
        currency_explicit = '人民币' in header or bool(rmb_basis)
        pending = expanded and not currency_explicit and domestic_form and not alternative
        if (not unit or (not currency_explicit and not pending)
                or re.search(r'币种:(?!人民币)', header) or '调整数' in header or '调整金额' in header):
            if expanded:
                diagnostics['rejected_headers'].append([page+1,table,'unit_currency_or_transition'])
            continue
        # 排除会计准则变更/期初调整附表，不能仅凭“合并资产负债表”标题。
        if table == 'balance':
            period_ok = (f'{year}年{quarter*3}月' in header and
                         ('期初余额' in header or f'{year-1}年12月' in header))
            if expanded:
                prior_year_end=bool(re.search(fr'{year-1}年12月31日',header))
                opening=bool(re.search(fr'{year}年0?1月0?1日|期初余额|年初余额',header))
                period_ok = re.search(fr'{year}年0?{quarter*3}月',header) and (prior_year_end or opening)
                if opening and not prior_year_end:
                    diagnostics.setdefault('opening_comparisons_excluded',[]).append(page+1)
        else:
            period_ok = (f'{year}年度' in header and f'{year-1}年度' in header if quarter == 4 else
                         str(year) in header and str(year-1) in header and
                         (re.search(fr'1[-—至]{quarter*3}月', header) or
                          {1:'第一季度',2:'半年度',3:'前三季度'}[quarter] in header))
        if expanded and table != 'balance' and not period_ok:
            # 旧版季报“本期发生额/上期发生额”须同时有明确起讫期间或具名年初至报告期末标题。
            period_pair = (re.search('本期发生额|本期金额|本年累计', header)
                           and re.search('上期发生额|上期金额|上年同期累计', header))
            actual_period = re.search(fr'{year}年1(?:月1日)?[-—–~至到]{quarter*3}月',header)
            ytd_title = '年初' in compact(pages[page][index]) and '报告期末' in compact(pages[page][index])
            months = {1:'三', 2:'六', 3:'九', 4:'十二'}[quarter]
            ytd_end = (31, 30, 30, 31)[quarter-1]
            months_ended = re.search(fr'截至{year}年0?{quarter*3}月{ytd_end}日止{months}个月期间', header)
            named_half = quarter == 2 and f'{year}年半年度' in header
            period_ok = ((period_pair and (actual_period or ytd_title or named_half or quarter==1 and f'{year}年第一季度' in text[:1200]))
                         or pair and months_ended)
        if not period_ok:
            if expanded:
                diagnostics['rejected_headers'].append([page+1,table,'period_columns_unverified'])
            continue
        if expanded:
            diagnostics['recognized_tables'].append([page+1, table])
        scale = {'元': 1, '千元': 1000, '万元': 10000, '百万元': 1000000}[unit[1]]
        four = table == 'income' and quarter == 3 and re.search(r'7[-—至]9月', header)
        column_header = '项目' + pair if pair and not four else header
        columns=value_columns(column_header,year,quarter,table,four) if expanded else ((2,3) if four else (0,1))
        if columns is None:
            diagnostics['rejected_headers'].append([page+1,table,'column_order_unverified'])
            continue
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
                if expanded and field not in core_fields:
                    continue
                if not re.fullmatch('(?:' + LABELS[field] + r')(?:\((?:亏损|净亏损|损失|亏损总额).*|注释\d+|[七六五]、?\d+)?', label):
                    continue
                for prior, col in enumerate(columns):
                    number=numbers[col]
                    # 次年1月1日可能是新准则调整后的期初；仅当表头明示上年12月31日才登记其期末比较列。
                    if expanded and prior and table=='balance' and not prior_year_end:
                        continue
                    value = float(number.replace(',', '').replace('(', '-').replace(')', '')) * scale
                    period = item['quarter'] if not prior else f"{year-1}q{4 if table == 'balance' else quarter}"
                    key = period, field
                    results[key].append(dict(stock_code=item['symbol'], report_period=period, field=field,
                        amount_cny=value, disclosure_date=item['announced_on'], original_unit=unit[1],
                        scope='consolidated', currency='CNY', statement=table, accounting_standard='PRC_CAS' if cas else 'unspecified',
                        period_basis='instant' if table=='balance' else 'ytd',
                        source_url=item['url'], document_sha256=item['sha256'], pdf_page=p+1, column='comparative' if prior else 'current',
                        **({'currency_confirmation': 'explicit' if currency_explicit else 'needs_prior_cny',
                            'basis_confirmation':'explicit' if cas else 'needs_prior_cas'} if expanded else {})))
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
    if not expanded and item['url'].endswith('/1218110141.PDF'):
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
