"""全分区验收与同一事件包的登记、注销时钟复查。"""
from pathlib import Path
from itertools import batched
import json

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import cached_terms, checkpoint
from .csmar_indicator_pit import compute, decimal_value, dependencies
from .csmar_sector_statements import SectorHistory
from .infra.artifacts import json_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .style_finance import NAMESPACE, REF, RECIPE, register_terms
from .style_panel import FEATURES, PINS, PRIMARY
from .style_review import StyleReview, query_term

EVENTS=PROJECT_ROOT/'config/style_event_followthrough_v1.json'


def check_native_revisions(settings,con):
    cases=con.execute('''SELECT DISTINCT security_id,report_period,state_day,parent_roe_ttm,roe_native
        FROM raw_characteristics WHERE abs(parent_roe_ttm-roe_native)>0.00000051 ORDER BY 1,3''').df()
    unresolved=[]
    with SectorHistory(settings) as book:
        register_terms(book)
        for ids in batched(cases.security_id.unique().tolist(),32):
            issuers=book.lib.issuers(ids,'2018-03-31','2026-09-30')
            for sec in ids:
                issuer=issuers[sec]
                cached_terms(issuer,[])
                for row in cases.loc[cases.security_id.eq(sec)].itertuples(index=False):
                    period=row.report_period.date()
                    stamp=pd.Timestamp(row.state_day,tz='Asia/Shanghai')+pd.Timedelta(hours=15,minutes=1)
                    parts=[book.revision_term(issuer,n,p,stamp) for n,p in dependencies(RECIPE,period)]
                    spec=dict(RECIPE,denominator='positive')
                    current=compute(spec,period,[p['value'] for p in parts])
                    final=compute(spec,period,[p['final'] for p in parts])
                    if (not any(p['value']!=p['final'] for p in parts) or
                            abs(float(current)-row.parent_roe_ttm)>1e-12 or
                            abs(final-decimal_value(row.roe_native))>decimal_value('0.00000051')):
                        unresolved.append((sec,str(period),str(row.state_day)))
    if unresolved:
        raise ValueError(f'{len(unresolved)} unresolved parent formula/native states; first={unresolved[0]}')
    return dict(checked_states=len(cases),issuers=cases.security_id.nunique(),unresolved=0)


def validate(settings,public_documents,ifind_receipts):
    review=StyleReview(settings)
    r=review.r
    deps={k:review.pins[k] for k in ('panel','finance','market','diagnostics','accounts')}
    ledger=Path(ifind_receipts)/'requests.jsonl'
    deps.update(events=sha256(EVENTS),implementation=sha256(Path(__file__)),request_clock=sha256(ledger))
    project=read(EVENTS)
    root=settings.reports/NAMESPACE/'quality'/fingerprint(deps)
    def produce(out):
        files={}
        receipt=read(review.output('market','review'))['ifind']
        for name in ('policy','check'):
            source=Path(ifind_receipts)/(name+'.json')
            if read(source)!=receipt[name]:
                raise ValueError('iFinD receipt differs from admitted probe')
            files[name]=out/(name+'.json')
            json_new(files[name],receipt[name])
        calls=[json.loads(line) for line in ledger.read_bytes().splitlines()]
        expected=['get_limit_policy','get_data_volume','get_indicators','get_indicator_params',
                  'basic_data_service','basic_data_service','get_data_volume']
        if (len(calls)!=len(expected) or any(set(v)!={'at','endpoint'} or
                v['endpoint']!=('/api/v1/' if k=='basic_data_service' else '/ds_service_basic/api/v1/')+k or
                pd.Timestamp(v['at']).tzinfo is None for k,v in zip(expected,calls))):
            raise ValueError('unexpected request ledger')
        files['clock']=out/'requests.jsonl'
        files['clock'].write_bytes(ledger.read_bytes())
        args=[{},{},{'market':'A股','indicators':['总股本','A股总股本','优先股股本']},
              {'indicator':'ths_total_ashare_stock','function':'基础函数'},
              *[{'code':'300750.SZ','indicator':'ths_total_ashare_stock','date':day} for day in ('2023-04-25','2023-04-26')],{}]
        files['request_parameters']=out/'request_parameters.json'
        json_new(files['request_parameters'],[dict(**v,parameters=a,host='quantapi.51ifind.com') for v,a in zip(calls,args,strict=True)])
        for case in project['followthrough']:
            name=case['document']
            pdf=Path(public_documents)/(name+'.pdf')
            if sha256(pdf)!=case['sha256']:
                raise ValueError('follow-through source mismatch')
            dest=out/(name+'.pdf')
            dest.write_bytes(pdf.read_bytes())
            files[name]=dest
        parts=[review.month(m) for m in review.panel['months']]
        with duckdb.connect(config={'threads':3,'memory_limit':'2GB'}) as con:
            for key in ('raw_characteristics','style_exposures','parameters','model_features'):
                con.read_parquet([str(r.file(p[key])) for p in parts]).create_view(key)
            native=check_native_revisions(settings,con)
            bad={}
            for f in FEATURES:
                res=con.execute(f"""WITH d AS (SELECT trade_date,count({f}) n,avg({f}) mu,stddev_pop({f}) sd
                    FROM style_exposures GROUP BY trade_date)
                    SELECT count_if(CASE WHEN p.n_{f}>=100 AND p.sd_{f}>0 THEN d.n<>p.n_{f}
                         OR abs(d.mu)>1e-8 OR abs(d.sd-1)>1e-8 ELSE d.n<>0 END),count_if(d.n>0)
                    FROM d JOIN parameters p USING(trade_date)""").fetchall()[0]
                bad[f]=dict(failed_dates=res[0],estimated_dates=res[1])
            if any(x['failed_dates'] for x in bad.values()):
                raise ValueError('one or more estimated exposures failed count/mean/variance checks')
            flags=','.join(f'count_if(has_{f}<>({f} IS NOT NULL)::INT)' for f in PRIMARY)
            if any(con.execute('SELECT '+flags+' FROM model_features').fetchall()[0]):
                raise ValueError('model missingness mask disagrees')
            counts=con.execute("""SELECT count_if(cash_profit IS NOT NULL AND
                (consolidated_profit_ytd IS NULL OR consolidated_profit_ytd<=0)) AS invalid_cash_profit,
                count_if(leverage IS NOT NULL AND (assets IS NULL OR liabilities IS NULL OR assets<=0
                OR liabilities<0)) AS invalid_leverage,count_if(leverage>1) AS leverage_above_one,
                count_if(negative_growth_base) AS negative_growth_base,count_if(cash_ratio_magnitude_gt_100) AS cash_abs_gt100,
                count_if(parent_roe_ttm<0) AS loss_roe,count_if(parent_equity<=0) AS nonpositive_parent_equity,
                count_if(revised_term_visible) AS revised_term_visible,count_if(revised_dependency) AS revised_dependency,
                count_if(total_a_shares>0) AS current_snapshot_shares,count_if(shares_received_historically IS NOT NULL)
                AS historical_receipt_rows FROM raw_characteristics""").df().iloc[0].to_dict()
            if counts['invalid_cash_profit'] or counts['invalid_leverage']:
                raise ValueError('unchecked denominator entered financial values')
            nav=[]
            for key in ('R0','R1'):
                path=review.output('accounts',key+'_exposure')
                rec=con.execute("""SELECT max(abs(known_weight+cash_weight+unknown_weight-1)),min(unknown_weight),
                    count_if(known_weight=0 AND holding_conditional IS NOT NULL) FROM read_parquet(?)""",[str(path)]).fetchall()[0]
                if rec[0]>1e-8 or rec[1]<-1e-8 or rec[2]:
                    raise ValueError('holding weight or conditional exposure discrepancy')
                nav.append(dict(model=key,maximum_weight_difference=rec[0]))
            event_rows=[]
            cap=r.json(read(REF)['dataset'])
            for case in project['followthrough']:
                months=pd.period_range(case['start'],case['end'],freq='M').astype(str)
                paths=[str(r.file(cap['outputs']['capital_'+m])) for m in months]
                changes=con.execute("""WITH a AS (SELECT trade_date,total_a_shares,
                    lag(total_a_shares) OVER(ORDER BY trade_date) old FROM read_parquet(?)
                    WHERE stock_code=? AND trade_date BETWEEN ? AND ?) SELECT trade_date::DATE FROM a
                    WHERE old IS NOT NULL AND old<>total_a_shares ORDER BY 1""",
                    [paths,case['stock_code'],case['start'],case['end']]).fetchall()
                event_rows.append(dict(document=case['document'],changes=[str(x[0]) for x in changes],
                                       public_day=case['public_day'],scope='timing_evidence_only'))
            # 留下联合缺失模式，不把七项交集作为模型候选池。
            bits='+'.join(f'({f} IS NOT NULL)::INT*{1<<i}' for i,f in enumerate(PRIMARY))
            files['missing_patterns']=out/'patterns.parquet'
            con.execute(f"""COPY (SELECT stage,year(trade_date) AS year,price_volume_valid,{bits} AS mask,
                count(*) AS rows FROM raw_characteristics GROUP BY ALL ORDER BY ALL) TO ? (FORMAT PARQUET)""",
                [str(files['missing_patterns'])])
        cells=[query_term(settings,'600519.SH','profit','2022-12-31',day) for day in ('2024-04-03','2024-04-04')]
        if cells[0]['value']==cells[1]['value'] or cells[1]['version_path']!='dated_comparative_restatement':
            raise ValueError('known published correction failed actual source reader')
        report=out/'quality.json'
        json_new(report,dict(exposures=bad,counts={k:int(v) for k,v in counts.items()},account_weights=nav,native_revisions=native,
                             market_event_windows=event_rows,public_pdf_additions=len(project['followthrough']),
                             known_revision=[{k:c[k] for k in ('public_day','version_path','official_cell')} for c in cells]))
        files['review']=report
        return files,dict(months=len(parts),raw_rows=review.panel['statistics']['rows'])
    with exclusive_file_lock(settings.state/'style-quality-v1.lock'):
        checkpoint(settings,r,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
