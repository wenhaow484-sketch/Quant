"""已标明归母的金额及其可用区间。归属取字段定义，日期、竞争版本和实际金额分开核查。"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import re
import unicodedata

import duckdb

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .financial_filing_campaign import classify_title
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_parent_review import NAME,V5,worklist
from .replay_inputs import FrozenReader
from .style_panel import save

CENT = Decimal('0.005')
PARENT = 'B002000101'


def finite(value):
    return value is not None and Decimal(str(value)).is_finite()


def equal(left,right):
    return finite(left) and finite(right) and abs(Decimal(str(left))-Decimal(str(right)))<CENT


def correction_scope(code,label,table,side):
    """标准科目与名称冲突时保留歧义；明确的其他损益项目不会冒充归母更正。"""
    if side not in ('A',None) or table not in ('2',None):
        return 'other'
    name = re.sub(r'\s+','',unicodedata.normalize('NFKC',label or ''))
    named_parent = (('母公司' in name or '上市公司股东' in name or '归母' in name)
                    and ('净利润' in name or '净亏损' in name) and not any(
                        k in name for k in ('扣除','扣非','普通股','少数股东','每股','综合收益')))
    if named_parent:
        return 'parent' if side=='A' and table=='2' and code in (None,'',PARENT) else 'uncertain'
    if code==PARENT or (not code and not name):
        return 'uncertain'
    if not code and name in ('外币财务报表折算差额','重新计量设定受益计划变动额'):
        return 'other'
    if not code and not any(k in name for k in ('费用','收入','成本','损益','收益','折旧','减值','所得税','公允价值','净利润','其他利润')):
        return 'uncertain'
    return 'other'


@dataclass(frozen=True)
class Observation:
    amount: object
    version: str
    received_at: object
    compatible: bool
    reissued_on_public_day: bool
    initial_report: bool


def version_intervals(first,amount,by_day,observations,*,override=False):
    """发布当日仍用前一版。只在供应商具名科目的已知版本上设起点，后来的确认不能回填早期。"""
    if first is None or not finite(amount):
        return [],'missing_disclosure_or_amount','missing_disclosure_or_amount'
    permanent=set(by_day.get(None,{}))
    if any(finite(p.amount) and (not p.compatible or not equal(p.amount,amount)) for p in observations.get(None,[])):
        permanent.add('undated_supplier_version')
    if permanent:
        return [],'undated_version_event', 'undated_version_event'
    intervals=[]
    active=None
    first_reason=None
    later_terminal=min((d for d,fs in by_day.items() if d and 'later_terminal_after' in fs),default=None)
    for day in sorted({first,*[d for d in by_day if d and d>=first],*[d for d in observations if d and d>=first]}):
        reasons=set(by_day.get(day,{}))
        rows=observations.get(day,[])
        good=[p for p in rows if p.compatible and finite(p.amount)]
        other=any(not equal(p.amount,amount) for p in good)
        if other:
            reasons.add('supplier_amount_conflict')
        if len(rows)>1:
            reasons.add('same_day_supplier_version_conflict')
        if rows and not good and any(finite(p.amount) for p in rows):
            reasons.add('unresolved_snapshot_scope')
        hard=reasons & {'supplier_amount_conflict','competing_terminal','two_accounting_bases','filing_amount_conflict',
                        'field_guard','same_day_amount_conflict','same_day_supplier_version_conflict'}
        permanent.update(hard)
        soft=reasons & {'partial_correction','ambiguous_subject','unresolved_snapshot_scope'}
        snap=good[0] if len(rows)==1 and len(good)==1 and equal(good[0].amount,amount) else None
        periodic={x for x in reasons if x.startswith('periodic:')}
        if periodic and (len(periodic)!=1 or not snap or not snap.initial_report):
            soft.add('partial_correction')
        if later_terminal and day<later_terminal:
            soft.add('later_terminal_only')
        if active and (hard or soft or 'fence' in reasons):
            active['last_signal_day']=day
            active=None
        reason=next(iter(sorted(permanent)),None) or next(iter(sorted(soft)),None)
        if not reason and not active:
            if day==first:
                if override and (not snap or not snap.initial_report):
                    reason='reviewed_scope_without_matching_panda_version'
                elif override:
                    route='panda_parent_scope_resolved'
                elif periodic:
                    route='csmar_named_periodic_filing'
                elif 'estimate_documented' in reasons:
                    route='csmar_effective_estimate'
                elif 'current_print_matches' in reasons:
                    route='csmar_confirmed_current_report'
                elif 'after_matches' in reasons:
                    route='csmar_disclosed_after'
                else:
                    route='csmar_reported_parent'
            elif 'later_terminal_after' in reasons:
                route='csmar_disclosed_after'
            elif snap and snap.reissued_on_public_day:
                route='panda_dated_parent_republication'
            else:
                reason='awaiting_dated_republication'
            if not reason:
                active=dict(pub=day,amt=amount,route=route,last_signal_day=None,
                            panda_version=snap.version if snap else None,received_at=snap.received_at if snap else None)
                intervals.append(active)
        if day==first:
            first_reason=reason or active['route']
    return intervals,first_reason,next(iter(sorted(permanent)),None) or (
        'active' if active else 'no_dated_republication_after_barrier')


def supplier_inputs(con,reader):
    previous=read(V5)
    worklist(con,reader,previous)
    # V5 已核准的原件和修订事实；只复用其冻结结果。
    con.execute("""CREATE TEMP TABLE sample AS SELECT t.security_id,t.part,t.first_day,t.amt,t.member,t.pos,
        t.ep_opportunity,t.roe_opportunity FROM target t""")
    keys={(row[0],row[1]):row[2:] for row in con.sql('FROM sample ORDER BY security_id,part').fetchall()}
    # 供应商重发须有该发行人的实际披露日佐证；当日从多个版本中任选一个不构成历史证据。
    rows=con.sql("""SELECT t.security_id,t.part,p.announced_on::DATE AS published,p.parent_profit,p.version_id,p.retrieved_at::VARCHAR,
        coalesce(p.stock_code=t.security_id AND p.reported_currency IN ('unspecified_by_supplier','CNY')
        AND p.reported_unit IN ('unspecified_by_supplier','元') AND p.accounting_standard IN ('unspecified_by_supplier','PRC_CAS')
        AND p.balance_check='pass' AND p.current_assets IS NOT NULL AND p.current_liabilities IS NOT NULL,false) compatible,
        p.if_adjusted=1 AND EXISTS (SELECT 1 FROM dates d WHERE d.symbol=left(t.security_id,6) AND d.pub=p.announced_on::DATE),
        p.if_adjusted=0
        FROM target t JOIN snapshots p ON p.security_id=t.security_id AND p.report_end::DATE=t.part
        """).fetchall()
    observations=defaultdict(lambda:defaultdict(list))
    for sid,part,day,*values in rows:
        observations[sid,part][day].append(Observation(*values))
    return keys,observations


def collect_events(con,keys,reviews):
    events=defaultdict(lambda:defaultdict(set))
    reviews_by_row={(x['member'],x['offset']):x for x in reviews if 'member' in x}
    splits={(x['security_id'],x['part']):x for x in reviews if x['status']=='parent_split'}
    printed={(x['security_id'],x['part'],x['pub']):x for x in reviews if x['status']=='original_current'}
    overrides={}
    witnesses=defaultdict(set)
    guards=[]
    for key,(first,amount,*_) in keys.items():
        doc=splits.get((key[0],key[1].isoformat()))
        if doc and equal(amount,doc['amounts']['ordinary']) and doc['pub']==first.isoformat():
            overrides[key]=Decimal(doc['amounts']['parent'])
            witnesses[key].add(doc['document']+'@'+str(doc['page']))
    notices=defaultdict(set)
    for sid,part,ref in con.sql("""SELECT DISTINCT t.security_id,t.part,a.AnnouncementID FROM target t JOIN AEC_FinResAnn a
        ON a.Symbol=left(t.security_id,6) AND try_cast(a.DeclareDate AS DATE)=t.first_day
        AND list_contains(string_split(a.Accper,','),year(t.part)::VARCHAR)""").fetchall():
        notices[sid,part].add(ref)
    rows=con.sql("""SELECT t.security_id,t.part,e.event_day::DATE,e.ReportObject,e.state_role,e.AccountingSubjectCode,
        e.AccountingSubject,e.before_yuan,e.adjustment_yuan,e.after_yuan,e.link_status,e.amount_status,e.src_member,e.src_start,
        e.AnnouncementID,e.Title,e.original_notice_day::DATE,e.CorrectionDescription
        FROM target t JOIN events e ON e.security_id=t.security_id AND (e.stated_period::DATE=t.part OR
            (e.stated_period IS NULL AND try_cast(e.CorrectionYear AS INTEGER)=year(t.part)))
        WHERE e.state_role='A' OR e.state_role IS NULL""").fetchall()
    for sid,part,day,table,side,code,label,before,adjust,after,link,amount_status,member,pos,ref,title,original,kind in rows:
        key=sid,part
        flags=events[key][day]
        flags.add('fence')
        scope=correction_scope(code,label,table,side)
        if scope=='other':
            continue
        review=reviews_by_row.get((member,pos))
        amount=overrides.get(key,keys[key][1])
        if review:
            witnesses[key].add(review['document']+'@'+str(review['page']))
            result=review['status']
            if result=='prospective_estimate' and kind=='3' and after is None and scope=='parent' and day==keys[key][0]:
                flags.add('estimate_documented')
                continue
            if result=='policy_adjustment_only' and day:
                current=printed.get((sid,part.isoformat(),day.isoformat()))
                if current and equal(current['value'],amount):
                    witnesses[key].add(current['document']+'@'+str(current['page']))
                    guards.append((sid,part.replace(year=part.year-1),part,day,Decimal(current['prior']),current['document'],False))
                    flags.add('current_print_matches')
                    continue
            if result=='other_period' and review['affected_period']!=part.isoformat():
                guards.append((sid,review['affected_period'],part,day,after,review['document'],True))
                continue
            if result=='as_reported_vs_hypothetical' and equal(before,amount):
                continue
            if result=='rounded_after' and abs(after-amount)<Decimal(review['print_step'])/2:
                flags.add('after_matches');continue
            if result=='two_accounting_bases':
                flags.add('two_accounting_bases');continue
        if scope=='uncertain':
            flags.add('ambiguous_subject')
        elif after is not None and not equal(after,amount):
            flags.add('competing_terminal')
        elif after is not None and link in ('matched_id','matched_composite') and amount_status in (
                'exact','within_display_precision','adjustment_missing','before_missing'):
            flags.add('after_matches')
            if day and day>keys[key][0] and before is not None and not equal(before,amount):
                flags.add('later_terminal_after')
        elif after is None and before is not None and adjust is not None and not equal(before+adjust,amount):
            flags.add('competing_terminal')
        elif ((after is None or equal(after,amount) and amount_status in ('exact','within_display_precision','adjustment_missing'))
              and day==original==keys[key][0] and ref and kind in ('2','3')
              and classify_title(title or '')==(f'{part.year}q{(part.month+2)//3}','report')
              and not notices[key]-{ref}):
            flags.add('periodic:'+ref)
        else:
            flags.add('partial_correction')
    # 保守终止日。来源后来再次明确公布的同一归母科目可以建立新的区间。
    query="""SELECT DISTINCT t.security_id,t.part,try_cast(a.DeclareDate AS DATE) d,'fence' reason,NULL::DOUBLE v
        FROM target t JOIN AEC_FinResAnn a ON a.Symbol=left(t.security_id,6) AND list_contains(string_split(a.Accper,','),year(t.part)::VARCHAR)
        UNION ALL SELECT t.security_id,t.part,f.starts-1,f.route,f.amount FROM target t JOIN old_facts f
          ON (f.security_id,f.part,f.term)=(t.security_id,t.part,t.term)
        UNION ALL SELECT t.security_id,t.part,j.disclosure_date::DATE,CASE WHEN j.status='valid' THEN 'checked' ELSE 'fence' END,j.value
          FROM target t JOIN journal j ON j.security_id=t.security_id AND j.field=t.panda_field
           AND j.report_period=year(t.part)::VARCHAR||'q'||quarter(t.part)::VARCHAR
        UNION ALL SELECT t.security_id,t.part,g.day::DATE,'field_guard',NULL FROM target t JOIN guards g ON
          g.security_id=t.security_id AND g.field=t.panda_field AND g.report_period=year(t.part)::VARCHAR||'q'||quarter(t.part)::VARCHAR
          WHERE nullif(g.field_guard,'') IS NOT NULL
        UNION ALL SELECT t.security_id,t.part,z.disclosure_date::DATE,'checked',z.amount_cny::DOUBLE FROM target t JOIN prior_cells z
          ON z.stock_code=t.security_id AND z.field=t.panda_field AND z.report_period=year(t.part)::VARCHAR||'q'||quarter(t.part)::VARCHAR
          WHERE z.issuer_check IN ('labelled_stock_code','prior_confirmed_cover_name') AND z.scope='consolidated' AND z.currency='CNY'
          AND z.accounting_standard='PRC_CAS' AND z.period_basis='ytd' AND z.original_unit='元'
          AND z.reason IN ('matched','official_filing_without_supplier_row') AND z.pdf_page>0
          AND nullif(z.evidence_issue,'') IS NULL AND NOT coalesce(z.independent_conflict,false)"""
    for sid,part,day,route,value in con.sql(query).fetchall():
        key=sid,part
        if route in ('same_day_amount_conflict','field_guard'):
            flag=route
        elif value is not None and not equal(value,overrides.get(key,keys[key][1])):
            flag='filing_amount_conflict'
        else:
            flag='fence'
        events[key][day].add(flag)
    return events,overrides,witnesses,guards


def build_versions(settings,reviews):
    reader=FrozenReader(settings)
    v=read(V5)
    from .ml_finance_plan import PINS
    deps=dict(previous=v['panel'],queue=v['remaining'],sources=v['evidence'],periods=read(PINS)['periods'],
              reviews=reviews,engine=sha256(Path(__file__)),rules={n:sha256(Path(__file__).with_name(n+'.py'))
              for n in ('ml_parent_review','ml_profit_evidence')})
    folder=settings.reports/NAME/'versions'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':3,'memory_limit':'1700MB'}) as con:
            keys,observations=supplier_inputs(con,reader)
            events,overrides,witnesses,guard_rows=collect_events(con,keys,reader.json(reviews)['rows'])
            con.execute("""CREATE TABLE proofs(security_id VARCHAR,part DATE,term VARCHAR,pub DATE,amt DECIMAL(30,2),route VARCHAR,
                witness VARCHAR,last_signal_day DATE,panda_version VARCHAR,received_at TIMESTAMPTZ,raw_csmar DECIMAL(30,2))""")
            con.execute("""CREATE TABLE assessment(security_id VARCHAR,part DATE,first_day DATE,initial_decision VARCHAR,last_status VARCHAR,
                first_usable DATE,intervals INTEGER,ep_opportunity BIGINT,roe_opportunity BIGINT)""")
            con.execute("CREATE TABLE comparison_guards(security_id VARCHAR,part DATE,review_period DATE,pub DATE,expected_after DECIMAL(30,2),document VARCHAR,scope_change BOOLEAN)")
            facts=[];assessed=[]
            for key,(first,raw,member,pos,ep,roe) in keys.items():
                amount=overrides.get(key,raw)
                intervals,initial,last=version_intervals(first,amount,events[key],observations[key],override=key in overrides)
                source='|'.join([member+'@'+str(pos),*sorted(witnesses[key])])
                for x in intervals:
                    facts.append((*key,'parent_profit',x['pub'],x['amt'],x['route'],source,x['last_signal_day'],
                                  x['panda_version'],x['received_at'],raw))
                first_usable=intervals[0]['pub']+timedelta(days=1) if intervals else None
                assessed.append((*key,first,initial,last,first_usable,len(intervals),ep,roe))
            if facts:
                con.executemany('INSERT INTO proofs VALUES (?,?,?,?,?,?,?,?,?,?,?)',facts)
            con.executemany('INSERT INTO assessment VALUES (?,?,?,?,?,?,?,?,?)',assessed)
            if guard_rows:
                con.executemany('INSERT INTO comparison_guards VALUES (?,?,?,?,?,?,?)',guard_rows)
            outputs={k:out/(k+'.parquet') for k in ('proofs','assessment','comparison_guards')}
            for k,path in outputs.items():
                save(con,'FROM '+k+' ORDER BY ALL',path)
            counts=con.sql("""SELECT count(*),count_if(intervals>0),count_if(first_usable=first_day+1),
                count_if(first_usable>first_day+1) FROM assessment""").fetchall()[0]
        return outputs,dict(zip(('reviewed','with_intervals','first_day_next','later_only'),counts))
    with exclusive_file_lock(settings.state/'ml-parent-v6-versions.lock'):
        checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
