"""Reconcile a reviewed IPO quarter that explicitly applied the later annual lease transition."""
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import re

import duckdb

from .annual_recovery_companions import _sources
from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_disclosure import compact
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import RELEASE as V9, bind_ref, read
from .published_experiments import PublicationReader
from .style_panel import save
from .target_recovery_revenue import raw_editions, review_intervals, target_fields


ROUTE = 'printed_target_prior_lease_already_applied'
FOLLOWUP = 'printed_target_followup_asset_reclassification'


def _pages(reader, ref):
    import fitz
    with fitz.open(reader.file(ref)) as pdf:
        return [compact(page.get_text(sort=True)) for page in pdf]


def _statement_page(pages, period, values):
    """The reviewed quarter itself must explicitly attribute its balance change to the new lease standard."""
    day = f'{period.year}年{period.month}月{period.day}日'
    year_end = f'{period.year-1}年12月31日'
    subjects = {'assets':'资产总计','parent_equity':'归属于母公司所有者权益总计'}
    for num, text in enumerate(pages, 1):
        if not all(part in text for part in (
                '合并资产负债表(经审阅)主要数据单位:万元', day+year_end,
                f'公司于{period.year}年开始执行新租赁准则,新确认租赁负债所致')):
            continue
        for term, label in subjects.items():
            # PDF presents rounded ten-thousands. Exact cents are sourced from the two independent editions.
            visible = (values[term]/Decimal(10000)).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
            if label+format(visible,',.2f') not in text:
                break
        else:
            return num
    return None


def _annual_pages(pages, period, closing):
    month = f'{period.year}年1月1日'
    prev = f'{period.year-1}年12月31日'
    for header, p in enumerate(pages):
        if not all(mark in p for mark in ('首次执行新租赁准则调整首次执行当年年初财务报表相关情况',
                       '合并资产负债表','单位:元币种:人民币','项目'+prev+month+'调整数')):
            continue
        body=''.join(pages[header:header+4]).split('母公司资产负债表')[0]
        if not all(label+''.join(format(v,',.2f') for v in values) in body for label,values in closing.items()):
            continue
        if not (re.search(r'归属于母公司所有者权益([\d,]+\.\d{2})\1',body)
                and re.search(month+'的合并资产负债表中租赁负债在中报披露为.{1,45}重分类至一年内到期的+非流动负债中',body)
                and '年起首次执行新租赁准则追溯调整前期比较数据的说明□适用√不适用' in ''.join(pages[header:header+7])):
            continue
        return header+1
    return None


def _followup(c, reader, rec, main, part, previous):
    """The later notice must exhaustively reclassify balances and impairment expenses within their totals."""
    sid=rec['sid']
    day=rec['pub']
    if not str(previous)<day or part.year+1!=main.year:
        return
    document=rec['document']
    pages=_pages(reader,document)
    if len(pages)<3 or '证券代码:'+sid[:6] not in pages[0]:
        return
    scope=(f'本次会计差错更正仅影响{part.year-1}年度、{part.year}年度的应收账款、合同资产、应收票据、应收款项融资、'
           '信用减值损失及资产减值损失,对资产总额、负债总额、所有者权益总额及利润总额、净利润和归属于上市公司股东净利润不产生影响')
    if scope not in pages[0]:
        return
    rows=c.execute("""SELECT AnnouncementID,ReportObject,state_role,AccountingSubjectCode,before_yuan,adjustment_yuan,
        after_yuan,amount_status,link_status,stated_period,src_member,src_start FROM structured_events
        WHERE security_id=? AND event_day=? ORDER BY src_member,src_start""",[sid,day]).fetchall()
    groups={}
    for id_,table,state,code,before,delta,after,status,link,period,member,pos in rows:
        if (not id_ or not rec['url'].endswith('/'+id_+'.PDF') or link!='matched_id' or status!='exact'
                or not period or period.year!=part.year or (period.month,period.day)!=(12,31)
                or before is None or after is None or delta is None or not delta or before+delta!=after):
            return
        if state not in ('A','B','C','D') or table not in ('1','2'):
            return
        page=pages[1] if state in ('A','C') else pages[2]
        printed=''.join(format(v,',.2f') if v else '0' for v in (before,delta,after))
        if printed not in page:
            return
        group=groups.setdefault((state,table),{})
        if code in group:
            return
        group[code]=delta
    if len(groups)!=8:
        return
    for (state,table),values in groups.items():
        pairs=[('A001111000','A001128000')] if table=='1' else [('B001212000','B001307000')]
        if table=='1' and state in ('A','B'):
            pairs.append(('A001110000','A001127000'))
        if set(values)!={k for pair in pairs for k in pair} or any(values[a]+values[b]!=0 for a,b in pairs):
            return
    return '|'.join((f"followup={document['sha256']}@1-3",rec['url'],
                    'AEC='+','.join(member+'@'+str(pos) for *_,member,pos in rows)))


def publish_endpoint_annex(settings, revenue_ref):
    """Return a complete, deduplicated publication and its isolated new rows; frozen inputs stay immutable."""
    reader=PublicationReader(settings)
    base=reader.json(revenue_ref)
    original=base['dependencies']
    notices=reader.json(original['endpoint_notices'])
    queue=reader.json(original['queue'])
    pins=read(V9)
    if pins['evidence']!=original['evidence'] or pins['directory']!=original['directory']:
        raise ValueError('Endpoint annex inputs differ from revenue evidence')
    if any(sha256(Path(__file__).with_name(module+'.py'))!=digest
           for module,digest in original['implementation'].items()):
        raise ValueError('Endpoint annex uses a different version of the base evidence rules')
    directory=reader.json(reader.json(pins['directory'])['outputs']['directory'])['documents']
    dated={(d['symbol'],d['url']):d for d in directory}
    # The extra receipts belong to the two same-day annual annexes reviewed in this investigation.
    receipts={}
    for path in (settings.raw/'official_filings'/'target_recovery_v1'/'endpoint_notice_annex').glob('*/*/receipt.json'):
        rec=reader.json(file_reference(settings,path))
        key=(rec['sid'],rec['url'])
        if key not in dated or dated[key]['announced_on']!=rec['pub'] or dated[key]['kind']!='report':
            continue
        if rec['status']=='downloaded':
            reader.file(rec['document'])
            receipts[key]=file_reference(settings,path)
    followups=[file_reference(settings,path) for path in (settings.raw/'official_filings'/'target_recovery_v1'/
               'endpoint_notice_followup').glob('*/*/receipt.json')]
    documents={rec['path']:reader.json(rec)['document'] for rec in [*receipts.values(),*followups]}
    deps=dict(queue=original['queue'],revenue=revenue_ref,endpoint_notices=original['endpoint_notices'],
              annex_receipts=sorted(receipts.values(),key=lambda r:r['path']),followup_receipts=sorted(followups,key=lambda r:r['path']),
              annex_documents=documents,
              implementation=sha256(Path(__file__)),version_gates=original['implementation'])
    folder=settings.reports/'target_recovery_v1'/'endpoint_annex'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':2,'memory_limit':'700MB','temp_directory':str(out/'scratch')}) as c:
            for table,ref in [('src_days',queue['outputs']['days']),('old',base['outputs']['approved']),
                              ('review',notices['outputs']['notice_review']),('nom',base['outputs']['nominations'])]:
                bind_ref(c,reader,table,ref)
            c.execute("""CREATE TEMP VIEW days AS SELECT d.* FROM src_days d SEMI JOIN review r
                ON r.sid=d.security_id AND r.report_period=d.report_period""")
            target_fields(c)
            _sources(c,reader,pins)
            raw_editions(c)
            c.execute('CREATE TEMP TABLE proposals AS FROM nom WHERE false')
            reviewed=[]
            for sid,main,part,pub,id_,notice_url,notice_sha,outcome in c.sql(
                    'SELECT sid,report_period,part,pub,notice_id,url,sha,outcome FROM review ORDER BY sid').fetchall():
                reason=outcome
                if outcome=='other_same_day_statement_or_unknown_scope':
                    att=_reconcile(c,reader,receipts,dated,sid,main,part,pub,id_,notice_url,notice_sha)
                    if att:
                        w,received=att
                        c.execute("""INSERT INTO proposals SELECT * REPLACE (? AS route,concat_ws('|',witness,?) AS witness,
                            greatest(received,?) AS received) FROM nom WHERE (sid,report_period,part,pub)=(?,?,?,?)
                            AND route='target_reconfirmed_ipo_pair' AND term IN ('assets','parent_equity')""",
                            [ROUTE,w,received,sid,main,part,pub])
                        reason='reviewed_quarter_explicitly_used_annual_lease_basis'
                        for receipt in followups:
                            rec=reader.json(receipt)
                            if rec['sid']!=sid:
                                continue
                            follow=_followup(c,reader,rec,main,part,pub)
                            if follow:
                                c.execute("""INSERT INTO proposals SELECT * REPLACE (? AS route,?::DATE AS pub,
                                    concat_ws('|',witness,?) AS witness,greatest(received,?) AS received) FROM proposals
                                    WHERE route=? AND (sid,report_period,part,pub)=(?,?,?,?) AND ?::DATE<cutoff""",
                                    [FOLLOWUP,rec['pub'],follow,rec['received'],ROUTE,sid,main,part,pub,rec['pub']])
                reviewed.append((sid,main,part,pub,reason))
            c.execute('CREATE TEMP TABLE annex_review(sid VARCHAR,report_period DATE,part DATE,pub DATE,outcome VARCHAR)')
            c.executemany('INSERT INTO annex_review VALUES(?,?,?,?,?)',reviewed)
            c.execute("""CREATE TEMP TABLE structured_candidates AS SELECT sid,part,term,pub,amt,carrier,template,
                entity,route,witness,received,max(cutoff) cutoff FROM proposals GROUP BY ALL""")
            review_intervals(c,reader,pins)
            c.execute("""CREATE TEMP TABLE annex_approved AS SELECT a.* FROM approved a WHERE (a.route=? OR
                a.route=? AND EXISTS(SELECT 1 FROM proofs p WHERE p.route=? AND (p.sid,p.part,p.term,p.amt,p.carrier,
                    p.template,p.last_day)=(a.security_id,a.part,a.term,a.new_value,a.carrier,a.template,a.pub)
                    AND starts_with(a.witness,p.witness||'|') AND p.pub<a.pub)
                    AND NOT EXISTS(SELECT 1 FROM facts f WHERE (f.security_id,f.part,f.term,f.starts-1)=
                        (a.security_id,a.part,a.term,a.pub))
                    AND NOT EXISTS(SELECT 1 FROM new_revisions v WHERE v.sid=a.security_id AND v.pub=a.pub
                        AND v.part IN (a.part,a.carrier))
                    AND NOT EXISTS(SELECT 1 FROM journal j JOIN mapping9 m ON m.field=j.field WHERE
                        (j.security_id,m.term,j.disclosure_date)=(a.security_id,a.term,a.pub)
                        AND j.report_period=year(a.part)::VARCHAR||'q'||quarter(a.part)::VARCHAR)
                    AND NOT EXISTS(SELECT 1 FROM bal z,unnest(string_split(z.DeclareDate,',')) v(day) WHERE
                        (z.Stkcd,z.Accper::DATE,try_cast(trim(v.day) AS DATE))=(left(a.security_id,6),a.part,a.pub))
                    AND NOT EXISTS(SELECT 1 FROM observations9 o WHERE (o.sid,o.part,o.term,o.pub)=
                        (a.security_id,a.part,a.term,a.pub) AND (o.copies<>1 OR o.balance_check<>'pass' OR o.amt IS DISTINCT FROM a.new_value)))
                AND NOT EXISTS(SELECT 1 FROM old o WHERE (o.month_key,o.ord,o.field)=(a.month_key,a.ord,a.field))""",
                [ROUTE,FOLLOWUP,ROUTE])
            c.execute('CREATE TEMP TABLE combined AS FROM old UNION ALL BY NAME FROM annex_approved')
            if c.sql('SELECT count(*)-count(DISTINCT(month_key,ord,field)) FROM combined').fetchone()[0]:
                raise ValueError('Duplicate combined field day')
            paths={}
            for output,table in [('approved','combined'),('annex_approved','annex_approved'),('review','annex_review')]:
                paths[output]=out/(output+'.parquet')
                save(c,'FROM '+table+' ORDER BY ALL',paths[output])
            n,eligible=c.sql('SELECT count(*),count_if(price_volume_valid) FROM combined').fetchone()
            add,admit=c.sql('SELECT count(*),count_if(price_volume_valid) FROM annex_approved').fetchone()
            source_receipts=[reader.json(ref) for ref in [*receipts.values(),*followups]]
            return paths,dict(patches=n,eligible_patches=eligible,annex_patches=add,eligible_annex=admit or 0,
                              http_requests=sum(z['requests'] for z in source_receipts),
                              response_bytes=sum(z['response_bytes'] for z in source_receipts))
    with exclusive_file_lock(settings.state/'target_recovery_endpoint_annex.lock'):
        checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')


def _reconcile(c,reader,receipts,dated,sid,main,part,pub,id_,notice_url,notice_sha):
    vals=c.execute("""SELECT term,amt,witness FROM nom WHERE (sid,report_period,part,pub)=(?,?,?,?)
        AND route='target_reconfirmed_ipo_pair' AND term IN ('assets','parent_equity')""",[sid,main,part,pub]).fetchall()
    if len(vals)!=2 or {r[0] for r in vals}!={'assets','parent_equity'} or len({r[2] for r in vals})!=1:
        return
    member=vals[0][2].split('|')
    ipo_url=member[1]
    d=dated.get((sid,ipo_url))
    if not d or not (str(part)<=d['announced_on']<str(pub)):
        return
    key=fingerprint([sid,d['announced_on'],ipo_url])
    ipo=read(reader.settings.raw/'official_filings'/'ml_complete_v9'/'pdf_by_url'/key[:2]/(key+'.json'))
    if ipo['url']!=ipo_url:
        return
    offering=_pages(reader,ipo['document'])
    offer_pg=_statement_page(offering,part,{t:v for t,v,_ in vals})
    if not offer_pg:
        return
    ann=c.execute("""SELECT DISTINCT AnnouncementID FROM structured_events WHERE security_id=? AND event_day=?
        AND AnnouncementID IS DISTINCT FROM ?""",[sid,pub,id_]).fetchall()
    if len(ann)!=1 or not ann[0][0]:
        return
    au=[(k,r) for k,r in receipts.items() if k[0]==sid and dated[k]['announced_on']==str(pub)
        and dated[k]['announcement_id']==ann[0][0] and dated[k]['quarter']==str(part.year)+'q4']
    if len(au)!=1:
        return
    (_,url),ref=au[0]
    annual=reader.json(ref)
    bad=c.execute("""SELECT count(*) FROM structured_events WHERE security_id=? AND event_day=?
        AND AnnouncementID=? AND (ReportObject IS DISTINCT FROM '1' OR column_role IS DISTINCT FROM 'opening'
        OR state_role NOT IN ('C','D') OR state_role IS NULL OR stated_period IS DISTINCT FROM make_date(?,12,31)
        OR coalesce(AccountPolicyChgName,'') NOT LIKE '%租赁准则%')""",[sid,pub,ann[0][0],part.year]).fetchone()[0]
    flows=c.execute("""SELECT ReportObject,AccountingSubject,state_role,adjustment_yuan,link_status FROM structured_events
        WHERE security_id=? AND event_day=? AND AnnouncementID=? ORDER BY AccountingSubject,state_role""",
        [sid,pub,id_]).fetchall()
    totals=c.execute("""SELECT AccountingSubject, before_yuan,after_yuan,adjustment_yuan FROM structured_events
        WHERE (security_id,event_day,AnnouncementID)=(?,?,?) AND state_role='C' AND amount_status='exact'
        AND AccountingSubject IN ('资产总计','负债合计') AND before_yuan+adjustment_yuan=after_yuan""",[sid,pub,ann[0][0]]).fetchall()
    if bad or len(totals)!=2 or len({r[0] for r in totals})!=2 or totals[0][-1]!=totals[1][-1]:
        return
    nkey=fingerprint([sid,str(pub),notice_url])
    notice=read(reader.settings.raw/'official_filings'/'target_recovery_v1'/'endpoint_notices'/nkey[:2]/nkey/'receipt.json')
    if notice['url']!=notice_url or notice['document']['sha256']!=notice_sha:
        return
    policy=_pages(reader,notice['document'])
    if '运输成本从“销售费用”重分类至“营业成本”' not in policy[0]:
        return
    # This notice publishes the signed reclassification itself rather than separate before/after balances.
    delta={(name,scope):v for obj,name,scope,v,link in flows if obj=='2' and link=='matched_id' and v is not None}
    if len(flows)!=4 or set(delta)!={(name,scope) for name in ('销售费用','营业成本') for scope in ('C','D')}:
        return
    if any(delta['销售费用',scope]>=0 or delta['销售费用',scope]+delta['营业成本',scope]!=0 for scope in ('C','D')):
        return
    if not all(name+''.join(format(delta[name,scope],',.2f') for scope in ('C','D')) in policy[1]
               for name in ('销售费用','营业成本')):
        return
    report=_pages(reader,annual['document'])
    name=re.search(r'([\u4e00-\u9fff()]{4,36}股份有限公司)关于会计政策变更的公告',policy[0])
    if not name or name[1] not in ''.join(offering[:4]) or name[1] not in ''.join(report[:4]):
        return
    if ('证券代码:'+sid[:6]) not in policy[0] or '单位:元币种:人民币' not in ''.join(report):
        return
    annual_pg=_annual_pages(report,part,{row[0]:row[1:] for row in totals})
    if not annual_pg:
        return
    witness='|'.join((f"IPO={ipo['document']['sha256']}@{offer_pg}",ipo_url,
            f"annual={annual['document']['sha256']}@{annual_pg}-{annual_pg+4}",url,
            f"policy={notice_sha}@1-2",notice_url,'same_day_AEC='+id_+','+ann[0][0]))
    return witness,max(ipo['received'],annual['received'],notice['received'])
