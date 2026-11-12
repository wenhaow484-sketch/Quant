"""核对少量真实冲突的原件表头、列角色和对应金额。逐公司定位只存本机。"""
from decimal import Decimal
from datetime import date
from pathlib import Path
import re
import unicodedata

import duckdb

from .bulk_month import fingerprint
from .csmar_financial import read
from .financial_disclosure import compact
from .financial_filing_subjects import signature
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_finance_plan import PINS as V4
from .ml_parent_review import NAME
from .replay_inputs import FrozenReader
from .style_coverage_sources import bind

MONEY = re.compile(r'(?<![\d,])[-−]?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}(?!\d)')


def values(line):
    return [Decimal(m.replace(',','').replace('−','-')) for m in MONEY.findall(unicodedata.normalize('NFKC',line))]


def match_pair(lines,before,after,label,order):
    """金额来自同一行，印刷科目可在相邻行折行。仅文字和金额角色同时符合时签收。"""
    hits = []
    for i,line in enumerate(lines):
        nums = values(line)
        if before not in nums or after not in nums or before==after:
            continue
        context = compact(''.join(lines[max(0,i-1):i+2]))
        # 有些公告把长科目折在金额两边，去掉数字后仍需看见完整的归母科目。
        words = re.sub(r'[-−\d,.]+','',context)
        if label not in words or (nums.index(before)<nums.index(after))!=(order=='before_after'):
            continue
        hits.append(i+1)
    return hits[0] if len(hits)==1 else None


def reported_split(page,year):
    """冲突专用：同一合并利润表须同时满足两条所有权归属恒等式。单位由本页表头读取。"""
    lines=[s.strip() for s in page.get_text(sort=True).splitlines() if s.strip()]
    header=compact(''.join(lines[:7]))
    if '合并利润表' not in header or '人民币千元' not in header or f'{year}年{year-1}年' not in header:
        return None
    def amount(label):
        matches=[re.match(r'\s+([\d,]+|\([\d,]+\))\s+',line[len(label):])
                 for line in lines if line.startswith(label)]
        if len(matches)!=1 or not matches[0]:
            return None
        raw=matches[0][1].replace(',','')
        return Decimal('-'+raw[1:-1] if raw.startswith('(') else raw)*1000
    ordinary,other,net,minority=(amount(k) for k in ('归属于母公司普通股股东','归属于永续票据持有者','净利润/(亏损)','少数股东损益'))
    if None in (ordinary,other,net,minority) or net-minority!=ordinary+other:
        return None
    return dict(parent=str(net-minority),ordinary=str(ordinary),group=str(net),minority=str(minority),other=str(other))


def estimate_start(pages,spec):
    """核对实际执行条款与不追溯说明。模拟测算的假设起始日不能作生效日。"""
    page=pages[spec['row_page']-1]
    anchor=compact(spec['effective_anchor'])
    if anchor not in page:
        return None
    pos=page.index(anchor)
    prefix=re.split(r'[。；;]',page[:pos])[-1][-35:]
    if re.search('假设|假如|模拟|如若',prefix+anchor):
        return None
    dates=re.findall(r'(20\d\d)年(\d{1,2})月(\d{1,2})日',anchor)
    if len(dates)!=1 or not re.search('执行|开始|计提|核算|变更生效日期',anchor):
        return None
    document=''.join(pages)
    if not all(compact(v) in document for v in spec['anchors']) or '审议通过' not in document:
        return None
    if re.search(r'尚需.{0,12}(?:提交|提请).{0,12}股东[大会]+审议',document):
        return None
    nonretro=bool(re.search(r'(?:无需|不涉及|不进行|不[做作需]).{0,42}追溯调整',document))
    explicit_exception=('不涉及对以前年度财务数据的调整' in document and '不涉及对以前年度财务数据的调整' in spec['anchors'])
    if not (nonretro and '未来适用法' in document or explicit_exception):
        return None
    return date(*(int(x) for x in dates[0]))


def printed_parent(lines,label):
    matches=[values(line) for line in lines if label in compact(line)]
    return matches[0] if len(matches)==1 and len(matches[0])==2 else None


def extract(settings,documents,plan):
    import fitz

    reader=FrozenReader(settings)
    docs=reader.json(documents)['documents']
    recipe=read(Path(plan))
    folder=settings.reports/NAME/'reviews'/fingerprint(dict(documents=documents,plan=fingerprint(recipe),engine=sha256(Path(__file__)),
                                                          fitz=fitz.VersionBind,history=read(V4)['history']))
    folder.mkdir(parents=True,exist_ok=True)
    dest=folder/'reviews.json'
    with exclusive_file_lock(folder/'review.lock'):
        if dest.exists():
            return file_reference(settings,dest)
        plan_path=folder/'locations.json'
        if not plan_path.exists():
            json_new(plan_path,recipe)
        if read(plan_path)!=recipe:
            raise ValueError('review recipe changed')
        catalog=reader.json(reader.json(read(V4)['history'])['dependencies']['catalog'])
        details=[]
        with duckdb.connect() as con:
            bind(con,'events',[reader.file(catalog['events'])])
            for d in docs:
                if 'document' not in d:
                    details.append(dict(d,status='official_source_unlocated'));continue
                item=dict(security_id=d['security_id'],part=d['part'],pub=d['pub'],notice=d['notice'],
                          document=d['document']['sha256'],url=d['url'])
                spec=recipe.get(d['notice'])
                if not spec:
                    details.append(dict(item,status='not_an_independent_terminal'));continue
                with fitz.open(reader.file(d['document'])) as pdf:
                    _,codes=signature(pdf)
                    cover=compact(pdf[0].get_text(sort=True))
                    if d['security_id'][:6] not in codes and (codes or spec['issuer'] not in cover):
                        details.append(dict(item,status='issuer_not_matched'));continue
                    page=spec['row_page']
                    lines=[s for s in pdf[page-1].get_text(sort=True).splitlines() if s.strip()]
                    if spec['kind']=='parent_split':
                        split=reported_split(pdf[page-1],int(d['part'][:4]))
                        details.append(dict(item,status='parent_split' if split else 'unresolved_print',page=page,amounts=split))
                        continue
                    if spec['kind']=='prospective_estimate':
                        onset=estimate_start([compact(p.get_text(sort=True)) for p in pdf],spec)
                        loc=con.execute("""SELECT DISTINCT src_member,src_start FROM events WHERE security_id=?
                            AND stated_period::DATE=? AND event_day::DATE=? AND AnnouncementID=? AND CorrectionDescription='3'
                            AND state_role='A' AND ReportObject='2' AND (AccountingSubjectCode='B002000101' OR
                            (nullif(AccountingSubjectCode,'') IS NULL AND regexp_matches(AccountingSubject,'(归母|母公司|上市公司股东).*净利润')))
                            AND after_yuan IS NULL""",
                            [d['security_id'],d['part'],d['pub'],d['notice']]).fetchall()
                        if loc and onset:
                            details.extend(dict(item,status='prospective_estimate',effective_on=onset.isoformat(),page=page,
                                                member=m,offset=i) for m,i in loc)
                        else:
                            details.append(dict(item,status='estimate_effective_date_or_treatment_unresolved'))
                        continue
                    header=compact(''.join(pdf[i-1].get_text(sort=True) for i in spec['header_pages']))
                    if not all(compact(w) in header for w in spec['anchors']):
                        details.append(dict(item,status='header_not_matched'));continue
                    if spec['kind']=='original_current':
                        pair=printed_parent(lines,spec['label'])
                        ok=pair is not None and '单位:元' in header and (
                            '合并年初到报告期末利润表' in header and '本期发生额上期发生额' in header or
                            '合并利润表' in header and d['part'].endswith('-12-31') and
                            str(int(d['part'][:4]))+'年度'+str(int(d['part'][:4])-1)+'年度' in header)
                        details.append(dict(item,status='original_current' if ok else 'original_column_unresolved',
                                            value=str(pair[0]) if ok else None,prior=str(pair[1]) if ok else None,page=page))
                        continue
                    if spec['kind']=='policy_adjustment_only':
                        text=compact(''.join(lines))
                        segment=text.partition(spec['period_anchor'])[2]
                        match=re.search(r'(增加|减少)归属于母公司股东的净利润([\d,.]+)万元',segment)
                        adj=(Decimal(match[2].replace(',',''))*(1 if match[1]=='增加' else -1)*10000) if match else None
                        loc=con.execute("""SELECT DISTINCT src_member,src_start FROM events WHERE security_id=? AND
                            stated_period::DATE=? AND event_day::DATE=? AND AnnouncementID=? AND CorrectionDescription='2'
                            AND state_role='A' AND ReportObject='2' AND AccountingSubjectCode='B002000101'
                            AND before_yuan IS NULL AND after_yuan IS NULL AND adjustment_yuan=?""",
                            [d['security_id'],d['part'],d['pub'],d['notice'],adj]).fetchall()
                        details.extend([dict(item,status='policy_adjustment_only',member=m,offset=i,page=page,
                                             adjustment=str(adj)) for m,i in loc] or [dict(item,status='policy_effect_unresolved')])
                        continue
                    events=con.execute("""SELECT DISTINCT src_member,src_start,before_yuan,after_yuan FROM events
                        WHERE security_id=? AND stated_period::DATE=? AND event_day::DATE=? AND AnnouncementID=?
                        AND state_role='A' AND ReportObject='2' AND AccountingSubjectCode='B002000101'
                        AND before_yuan IS NOT NULL AND after_yuan IS NOT NULL""",
                        [d['security_id'],d['part'],d['pub'],d['notice']]).fetchall()
                    hits=[]
                    for member,offset,before,after in events:
                        scale=Decimal(10000) if spec.get('unit')=='万元' else Decimal(1)
                        if scale!=1 and '单位:万元' not in header:
                            continue
                        row=match_pair(lines,before/scale,after/scale,spec['label'],spec['order'])
                        if row:
                            hits.append(dict(item,status=spec['kind'],page=page,row=row,member=member,offset=offset,
                                             affected_period=spec['affected_period'],before=str(before),after=str(after),
                                             print_step=str(scale/100)))
                    details.extend(hits or [dict(item,status='amount_pair_not_matched')])
        json_new(dest,dict(documents=documents,plan=file_reference(settings,plan_path),rows=details))
    return file_reference(settings,dest)
