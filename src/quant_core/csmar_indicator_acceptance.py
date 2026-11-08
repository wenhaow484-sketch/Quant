"""Real, outcome-blind CSMAR acceptance: native cross-checks, release clocks and a frozen signal."""
import csv
import json
import tempfile
import uuid
from collections import Counter,defaultdict
from datetime import date
from pathlib import Path

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import copy_query,read
from .csmar_indicator_library import IndicatorLibrary,local_stamp
from .csmar_indicator_pit import Unavailable,dependencies,decimal_value
from .csmar_pit import parse_day
from .csmar_verify import source_fields
from .lake import json_new,sha256,utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference

KIND='csmar_indicator_acceptance_v1'


def source_sample(lib):
    """Three positions per distinct member, including both equity-statement shards."""
    raw={v['sha256']:v for v in lib.wide['archived'].values()}
    result={}
    for table,parts in lib.wide['parts'].items():
        for digest,part in parts.items():
            meta=part['metadata']
            header=meta['header']
            path=lib.reader.file(part['parquet'])
            columns=','.join('"'+c+'"' for c in header)
            seen=set()
            with lib.reader.file(raw[digest]).open('rb') as f:
                for start,order in [(0,'ASC'),(meta['byte_end']//2,'ASC'),(0,'DESC')]:
                    row=lib.con.execute(f"""SELECT src_start,src_end,src_parse,{columns} FROM read_parquet(?)
                         WHERE src_start>=? ORDER BY src_start {order} LIMIT 1""",[str(path),start]).fetchone()
                    if not row:
                        continue
                    pos,end,status,*values=row
                    f.seek(pos)
                    original=source_fields(f.read(end-pos),meta['encoding'],header,table,status=='recovered_text_quote')
                    if original!=tuple(values):
                        raise ValueError('native cell mismatch in '+table)
                    seen.add(pos)
            result[digest]=dict(table=table,rows=len(seen),cells=len(seen)*len(header))
    return result


def compare_exports(lib):
    """Compare terminal FI and FS for all unambiguous frozen identities at the prespecified period.
    This is a same-vendor definition check, independent of the historical-use decision."""
    period=date.fromisoformat(lib.policy['design_period'])
    c=lib.con
    result={}
    for spec in lib.specs.values():
        if spec.get('hold'):
            result[spec['id']]=dict(status=spec['hold'])
            continue
        _,table,field=spec['id'].split('.')
        source=dependencies(spec,period)
        joins=[]
        selects=[]
        for i,(term,p) in enumerate(source):
            t,code,_=lib.policy['terms'][term]
            joins.append(f"""LEFT JOIN (SELECT Stkcd,first(try_cast("{code}" AS DOUBLE)) AS v FROM {t}
                WHERE Accper='{p}' AND Typrep='A' GROUP BY 1 HAVING count(*)=1) d{i} USING (Stkcd)""")
            selects.append(f'd{i}.v x{i}')
        formula=spec['formula']
        a,b='x0','x1'
        if formula.startswith('growth_yoy'):
            a='(x0-x1)'
            if formula=='growth_yoy_abs':
                b='abs(x1)'
        elif formula=='gross_margin':
            a,b='(x0-x1)','x0'
        elif formula.startswith('ttm'):
            nf=1 if period.month==12 else 3
            a='x0' if nf==1 else '(x0+x1-x2)'
            b=f'((x{nf}+x{nf+1})/2)' if formula=='ttm_mean' else f'x{nf}'
        conditions=[b+('>0' if spec['denominator']=='positive' else '<>0')]
        if spec.get('nonnegative_numerator'):
            conditions.append(a+'>=0')
        calc=f"CASE WHEN {' AND '.join(conditions)} THEN {a}/nullif({b},0) END"
        sql=f"""WITH native AS (SELECT Stkcd,first(try_cast("{field}" AS DOUBLE)) native FROM {table}
                  JOIN identity_map ON Stkcd=symbol WHERE Accper=? AND Typrep='A' AND Source='0'
                  GROUP BY Stkcd HAVING count(*)=1),
            cells AS (SELECT native, {','.join(selects)} FROM native {' '.join(joins)}),
            delta AS (SELECT native, {calc} calculated FROM cells),
            err AS (SELECT *,abs(calculated-native) e FROM delta)
            SELECT count(*),count(native),count(calculated),count(e),count_if(e<=?),
              count_if(e>?),median(e),max(e),
              count_if((native IS NULL)<>(calculated IS NULL)) FROM err"""
        tolerance=float(lib.policy['tolerance'])
        row=c.execute(sql,[period.isoformat(),tolerance,tolerance]).fetchone()
        names=('identities','native_non_null','recomputed_non_null','paired','within_rounding','differ',
               'median_absolute_difference','max_absolute_difference','one_side_missing')
        result[spec['id']]=dict(zip(names,row))
    return result


def date_checks(lib):
    counts=lib.con.execute("""WITH regular AS (SELECT Stkcd,Accper,Sctcd,
       min(try_cast(Annodt AS DATE)) d,count(distinct Annodt) n FROM IAR_Rept
       WHERE Reptyp=CASE right(Accper,5) WHEN '03-31' THEN '1' WHEN '06-30' THEN '2'
       WHEN '09-30' THEN '3' WHEN '12-31' THEN '4' END GROUP BY 1,2,3),
       scheduled AS (SELECT Stkcd,Accper,Sctcd,min(try_cast(Actudt AS DATE)) a,
       count(distinct Actudt) n,min(try_cast(Firforecdt AS DATE)) plan FROM IAR_Forecdt GROUP BY 1,2,3)
       SELECT count(*),count_if(d=a),count_if(d<>a),count_if(d IS NOT NULL AND a IS NULL),
       count_if(a IS NOT NULL AND d IS NULL),count_if(plan IS NOT NULL AND plan<>a),
       count_if(regular.n>1 OR scheduled.n>1)
       FROM regular FULL JOIN scheduled USING(Stkcd,Accper,Sctcd)""").fetchone()
    return dict(zip(('source_key_union','both_equal','both_different','regular_actual_only','schedule_actual_only',
                     'reservation_differs_from_actual','multiple_dates_on_key'),counts))


def equity_action_checks(lib):
    """Trace two denominator changes to the company's equity statement. Execution dates are separate."""
    period=date.fromisoformat(lib.policy['design_period'])
    prior=period.replace(year=period.year-1)
    result={}
    for col in ('Fn04622','Fn04634','Fn04635'):
        query=f"""SELECT i.security_id,f.Accper,f.SubjectCode,f.SubjectName, f.{col},
                  prior.A003101000,a.A003101000,fi.F090101C,fi.F090102C,
                  f.src_member,f.src_start,fi.src_member,fi.src_start
            FROM FN_FN046 f JOIN identity_map i ON f.Stkcd=i.symbol
            JOIN FS_Combas a ON a.Stkcd=f.Stkcd AND a.Accper=f.Accper AND a.Typrep='A'
            JOIN FS_Combas prior ON prior.Stkcd=f.Stkcd AND prior.Accper=? AND prior.Typrep='A'
            JOIN FI_T9 fi ON fi.Stkcd=f.Stkcd AND fi.Accper=f.Accper AND fi.Typrep='A' AND fi.Source='0'
            WHERE f.Accper=? AND f.Typrep='A' AND f.DataSources='0' AND f.SubjectCode='1'
            AND try_cast(f.{col} AS DOUBLE)>0 AND a.A003101000<>prior.A003101000
            AND try_cast(fi.F090101C AS DOUBLE)<>try_cast(fi.F090102C AS DOUBLE)
            ORDER BY i.security_id,f.src_start LIMIT 1"""
        result[col]=lib.con.execute(query,[str(prior),str(period)]).fetchone()
    return result


def source_cases(lib,settings):
    legacy=read(PROJECT_ROOT/'config/csmar_financial_release_v1.json')
    checker=lib.reader.json(legacy['acceptance'])['case_checks']
    if checker['status']!='two_filing_cells_and_event_match':
        raise ValueError('original filing evidence unavailable')
    issuer=lib.issuer('300697.SZ')
    p=date(2025,9,30)
    case={}
    before,after=sorted(checker['filing_cells'],key=lambda r:r['day'])
    expected=[None,before['amount_cny'],before['amount_cny'],after['amount_cny']]
    for (stamp,_),want in zip(sorted(checker['boundaries'].items()),expected,strict=True):
        try:
            value=issuer.term('assets',p,local_stamp(stamp))['value']
        except Unavailable as err:
            if want is not None or str(err)!='dependency_not_yet_disclosed':
                raise
            value=None
        case[stamp]=dict(value=str(value) if value is not None else None,
                         matches=value==decimal_value(want))
    if not all(item['matches'] for item in case.values()):
        raise ValueError('real correction amounts or historical clocks disagree')
    # Run the ratio as well: an old balance correction reaches the active dependent ratio.
    rid='csmar.FI_T5.F050201B'
    features=lib.features([dict(security_id='300697.SZ',decision_at=k) for k in sorted(case)], [rid],
                          purpose=lib.policy['purpose'])
    if not (features[0]['period']=='2025-06-30' and all(f['period']==str(p) for f in features[1:])
            and features[1]['value']==features[2]['value'] and features[2]['value']!=features[3]['value']
            and all(f['value'] is not None for f in features)):
        raise ValueError('actual ROA did not follow original and corrected disclosures')
    holds={}
    for security,period,days in [('601330.SH','2018-12-31',['2019-03-29','2019-05-01']),
                                 ('002317.SZ','2020-12-31',['2021-04-28','2022-04-27'])]:
        issuer=lib.issuer(security)
        check=[]
        for d in days:
            try:
                fact=issuer.term('assets',parse_day(period),local_stamp(d+'T15:01:00+08:00'))
                check.append(dict(day=d,value=str(fact['value']),reason=None))
            except Unavailable as err:
                check.append(dict(day=d,value=None,reason=str(err)))
        opening=str(int(period[:4])+1)+'-01-01'
        holds[security]=dict(asof=check,exported_year_end=lib.history(security,'csmar.FS_Combas.A001000000',period,period),
                             exported_opening=lib.history(security,'csmar.FS_Combas.A001000000',opening,opening))
    if holds['601330.SH']['asof'][1]['reason']!='official_closing_evidence_disagrees':
        raise ValueError('known formal restatement was silently treated as an unchanged final value')
    # Deliberately use an unequal pair to test the meaning of the two denominators, not returns.
    cutoff=lib.policy['design_period']
    difference=lib.con.execute("""SELECT security_id,Accper,F090101C,F090102C,src_member,src_start
        FROM FI_T9 JOIN identity_map ON Stkcd=symbol WHERE Typrep='A' AND Source='0' AND Accper=?
        AND try_cast(F090101C AS DOUBLE)<>try_cast(F090102C AS DOUBLE)
        ORDER BY security_id,src_member,src_start LIMIT 1""",[cutoff]).fetchone()
    if not difference:
        raise ValueError('no unequal per-share denominator example')
    eps=lib.features([dict(security_id=difference[0],decision_at=lib.policy['design_signal'])],
                     ['csmar.FI_T9.F090101C','csmar.FI_T9.F090102C'],purpose=lib.policy['purpose'])
    if eps[1]['value'] is not None or eps[1]['reason']!='latest_share_date_and_corporate_actions_unknown':
        raise ValueError('unanchored share capital was admitted')
    capital=lib.con.execute("""SELECT Accper,A003101000 FROM FS_Combas WHERE Stkcd=? AND Typrep='A'
          AND right(Accper,5) IN ('03-31','06-30','09-30','12-31') AND Accper>=?
          ORDER BY Accper,src_start""",[difference[0][:6],cutoff]).fetchall()
    changes=[dict(period=b[0],prior=a[1],current=b[1]) for a,b in zip(capital,capital[1:]) if a[1] and b[1] and a[1]!=b[1]]
    ipo=lib.con.execute("""SELECT i.security_id,f.Accper, f.src_member,f.src_start FROM FI_T1 f
        JOIN identity_map i ON f.Stkcd=i.symbol WHERE f.Source='1' AND f.Typrep='A' AND f.Accper>=?
        AND NOT EXISTS(SELECT 1 FROM FI_T1 r WHERE r.Stkcd=f.Stkcd AND r.Accper=f.Accper AND r.Source='0' AND r.Typrep='A')
        ORDER BY i.security_id,f.Accper,f.src_start LIMIT 1""",[lib.policy['first_period']]).fetchone()
    ipo_reason=None
    if ipo:
        try:
            lib.issuer(ipo[0]).term('assets',parse_day(ipo[1]),local_stamp(lib.policy['design_signal']))
        except Unavailable as exc:
            ipo_reason=str(exc)
        if not ipo_reason:
            raise ValueError('IPO-only data was assigned a regular report time')
    return dict(official_evidence=legacy['acceptance'],actual_asset_boundaries=case,actual_ratio_boundaries=features,
                formal_and_opening_cases=holds,per_share_different_denominators=difference,epsilon_features=eps,
                subsequent_paid_in_capital_changes=changes,equity_statement_controls=equity_action_checks(lib),
                share_change_effective_day='unconfirmed_without_dated_corporate_actions',
                ipo_only_source=ipo,ipo_reason=ipo_reason)


def accept(settings,catalog_ref):
    """Never opens a return/label column. Saves each candidate and each missing cell."""
    frozen=read(PROJECT_ROOT/'config/financial_exploration_release_v1.json')['dataset']
    with IndicatorLibrary(settings,catalog_ref) as lib:
        signal=local_stamp(lib.policy['design_signal'])
        month=lib.reader.json(frozen)['months'][signal.strftime('%Y-%m')]
        keys=lib.con.execute("""SELECT security_id,strftime(trade_date,'%Y-%m-%d') FROM read_parquet(?)
                 WHERE trade_date=? ORDER BY security_id,stock_code""",
                 [str(lib.reader.file(month)),signal.date()]).fetchall()
        actual_clock=lib.con.execute("""SELECT count(*) FROM read_parquet(?) WHERE trade_date=?
             AND (feature_available_at IS NULL OR feature_available_at<>?::TIMESTAMPTZ)""",
             [str(lib.reader.file(month)),signal.date(),signal.isoformat()]).fetchone()[0]
        if not keys or actual_clock:
            raise ValueError('frozen signal timestamp or original key denominator unavailable')
        deps=dict(catalog=catalog_ref,engine=lib.rules,checker=sha256(Path(__file__)),
                  frozen_keys=month,old_evidence=read(PROJECT_ROOT/'config/csmar_financial_release_v1.json')['acceptance'])
        digest=fingerprint(deps)
        folder=settings.reports/KIND/digest[:24]
        folder.mkdir(parents=True,exist_ok=True)
        manifest=folder/'manifest.json'
        with exclusive_file_lock(settings.state/'csmar_indicator_acceptance.lock'):
            if manifest.exists():
                saved=lib.reader.json(file_reference(settings,manifest))
                for ref in saved['outputs'].values():
                    lib.reader.file(ref)
                return manifest,True
            dest=folder/uuid.uuid4().hex[:12]
            dest.mkdir()
            counts=defaultdict(Counter)
            outputs={}
            cases=source_cases(lib,settings)
            chosen=lib.features([dict(security_id=i,decision_at=signal) for i in lib.policy['case_ids']],
                                list(lib.specs),purpose=lib.policy['purpose'])
            report=dict(dates=date_checks(lib),same_source=compare_exports(lib),cases=cases,source_cells=source_sample(lib),
                        named_control_coverage={i:dict(Counter(r['reason'] or 'available' for r in chosen if r['security_id']==i))
                                                for i in lib.policy['case_ids']},scope_end=str(lib.through),
                        frozen_signal=signal.isoformat(),rows_in_frozen_pool=len(keys),models='not_run',label_columns_read=[])
            candidates=(dict(security_id=k,decision_at=signal) for k,_ in keys)
            with tempfile.TemporaryDirectory(dir=dest) as tmp:
                csv_path=Path(tmp)/'signal.csv'
                with csv_path.open('x',encoding='utf-8',newline='') as f:
                    writer=csv.writer(f)
                    writer.writerow(['security_id','indicator_id','report_period','value','reason','trace'])
                    for r in lib.iter_features(candidates,list(lib.specs),purpose=lib.policy['purpose']):
                        state=r['reason'] or r['calculation']
                        counts[r['id']][state]+=1
                        writer.writerow([r['security_id'],r['id'],r['period'],r['value'],r['reason'],
                                         json.dumps(r,ensure_ascii=False,separators=(',',':'))])
                panel=dest/'frozen_signal.parquet'
                copy_query(lib.con,"""SELECT security_id,indicator_id,try_cast(report_period AS DATE) report_period,
                    try_cast(value AS DOUBLE) AS value,reason,trace FROM read_csv(?,header=true,all_varchar=true)""",panel,[str(csv_path)])
            total,nkeys=lib.con.execute("""SELECT count(*),count(DISTINCT (security_id,indicator_id))
                     FROM read_parquet(?)""",[str(panel)]).fetchone()
            if total!=len(keys)*len(lib.specs) or nkeys!=total:
                raise ValueError('feature/stock key expansion or loss')
            report.update(feature_cells=total,coverage=counts)
            outputs['bounded_signal']=file_reference(settings,panel)
            path=dest/'quality.json'
            json_new(path,report)
            outputs['quality']=file_reference(settings,path)
            json_new(manifest,dict(kind=KIND,id=digest,dependencies=deps,outputs=outputs,completed_at=utc_now()))
        return manifest,False
