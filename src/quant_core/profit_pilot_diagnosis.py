"""Reproduce evidence gaps of a published structured annual-profit comparison."""
import argparse
import json
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .config import load_settings
from .csmar_indicator_history import checkpoint
from .financial_filing_campaign import date_evidence
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_filings import quarter_end
from .ml_complete_queue import RELEASE, bind_ref, read
from .ml_disclosure_evidence import public_rows
from .ml_finance_plan import PINS as V4
from .published_experiments import PublicationReader
from .style_coverage_sources import bind
from .style_panel import save


KEY = 'sid,part,term,carrier'
ANNUAL = 'sid,part,term'
STATES = ('approved','rejected_only','no_nomination')


def prepare(con, reader, pins, release):
    structured = reader.json(release)
    if structured['dependencies']['v9_panel']!=pins['panel'] or structured['dependencies']['v9_evidence']!=pins['evidence']:
        raise ValueError('Evidence diagnosis must use the same frozen V9 release')
    evidence = reader.json(pins['evidence'])
    for name,ref in structured['outputs'].items():
        bind_ref(con,reader,name,ref)
    for name,key in [('original','proofs'),('dates','main_dates'),('old_decisions','decisions')]:
        bind_ref(con,reader,name,evidence['outputs'][key])
    bind_ref(con,reader,'traces',reader.json(pins['filings'])['outputs']['traces'])
    directory = reader.json(reader.json(pins['directory'])['outputs']['directory'])['documents']
    registered = [(fingerprint([v['symbol'],v['announced_on'],v['url']]),v['symbol'],quarter_end(v['quarter']),v['announced_on'])
                  for v in directory if v.get('kind')=='report' and v.get('quarter') and date_evidence(v)
                  and not any(w in v['title'] for w in ('摘要','英文','报告正文'))]
    public_rows(con,registered,'catalog_reports',dict(id='VARCHAR',sid='VARCHAR',part='DATE',pub='DATE'))
    core = reader.json(evidence['dependencies']['financial'])
    bind(con,'panda_files',[reader.file(p['file']) for p in core['partitions']])
    history = reader.json(read(V4)['history'])
    wide = reader.json(reader.json(history['dependencies']['catalog'])['dependencies']['wide'])
    bind(con,'fs_files',[reader.file(v['parquet']) for v in wide['parts']['FS_Comins'].values()])
    con.execute("""CREATE TEMP TABLE versions AS SELECT security_id sid,report_end::DATE part,announced_on::DATE pub,
        if_adjusted adj,net_profit::DECIMAL(32,2) net,parent_profit::DECIMAL(32,2) parent,
        count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies,
        (security_id=stock_code AND balance_check='pass' AND same_day_contents=1 AND
         reported_currency IN ('CNY','unspecified_by_supplier') AND reported_unit IN ('元','unspecified_by_supplier') AND
         accounting_standard IN ('PRC_CAS','unspecified_by_supplier') AND
         statement_package='balance_instant_income_and_cashflow_ytd_candidates') IS TRUE clean
        FROM panda_files p WHERE EXISTS(SELECT 1 FROM target_keys k WHERE
            k.sid=p.security_id AND p.report_end::DATE IN(k.part,k.carrier));
        CREATE TEMP TABLE statements AS SELECT Stkcd symbol,Accper::DATE part,B002000101::DECIMAL(32,2) parent,
            B002000000::DECIMAL(32,2) net FROM fs_files WHERE Typrep='A'
            QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1;
        CREATE TEMP TABLE regular AS SELECT symbol,period,min(pub) pub FROM dates
            WHERE NOT starts_with(member,'IPO|') GROUP BY 1,2""").fetchall()


def diagnose(con):
    con.execute("""CREATE TEMP TABLE stage AS SELECT k.*,d0.pub first_pub,d1.pub carrier_pub,
        CASE WHEN EXISTS(SELECT 1 FROM approved_fy a WHERE (a.sid,a.part,a.term,a.carrier)=(k.sid,k.part,k.term,k.carrier))
                 THEN 'approved' WHEN EXISTS(SELECT 1 FROM nominations n WHERE
                 (n.sid,n.part,n.term,n.carrier)=(k.sid,k.part,k.term,k.carrier)) THEN 'rejected_only'
                 ELSE 'no_nomination' END state,
        (SELECT string_agg(DISTINCT d.decision,',' ORDER BY d.decision) FROM decisions d WHERE
            (d.sid,d.part,d.term,d.carrier)=(k.sid,k.part,k.term,k.carrier)) gate
        FROM target_keys k LEFT JOIN regular d0 ON (d0.symbol,d0.period)=(left(k.sid,6),k.part)
        LEFT JOIN regular d1 ON (d1.symbol,d1.period)=(left(k.sid,6),k.carrier);
        CREATE TEMP TABLE chain AS SELECT k.sid,k.part,k.term,k.carrier,o.pub original_pub,o.amt original_amt,
            f.id AS traced,k.first_pub,k.carrier_pub,k.hi,y.clean AND y.copies=1 AND y.adj=1 AS later_valid,
            v.clean AND v.copies=1 AND v.adj=0 AS carrier_valid,CASE k.term WHEN 'profit' THEN y.net ELSE y.parent END=o.amt AS original_match,
            y.net=a.net AND y.parent=a.parent AND v.net=b.net AND v.parent=b.parent AS local_match
        FROM stage k LEFT JOIN original o ON (o.sid,o.part,o.term)=(k.sid,k.part,k.term) AND o.carrier=o.part
          AND o.template='general_only' AND o.route='printed_current' AND o.pub<k.hi
          AND split_part(o.witness,'|',3)='consolidated' AND split_part(o.witness,'|',4)='ytd'
        LEFT JOIN traces f ON f.sid=k.sid AND f.pub=o.pub AND f.sha=split_part(split_part(o.witness,'|',1),'@',1)
            AND f.status='located_fields' AND f.error IS NULL
        LEFT JOIN versions y ON (y.sid,y.part,y.pub)=(k.sid,k.part,k.carrier_pub)
        LEFT JOIN versions v ON (v.sid,v.part,v.pub)=(k.sid,k.carrier,k.carrier_pub)
        LEFT JOIN statements a ON (a.symbol,a.part)=(left(k.sid,6),k.part)
        LEFT JOIN statements b ON (b.symbol,b.part)=(left(k.sid,6),k.carrier)""").fetchall()
    order = [
        ('no_accepted_printed_annual','original_pub IS NOT NULL'),
        ('original_receipt_or_first_disclosure_mismatch','traced IS NOT NULL AND original_pub=first_pub'),
        ('later_carrier_date_missing','carrier_pub>original_pub AND carrier_pub<hi'),
        ('later_annual_edition_missing_or_invalid','later_valid'),
        ('later_current_package_missing_or_invalid','carrier_valid'),
        ('annual_edition_differs_from_printed','original_match'),
        ('native_profit_pairs_absent_or_different','local_match'),
    ]
    flags,conditions = [],[]
    for reason,condition in order:
        flags.append(condition)
        conditions.append(f"WHEN NOT coalesce(bool_or({' AND '.join(flags)}),false) THEN '{reason}'")
    con.execute(f"""CREATE TEMP TABLE first_failure AS SELECT {KEY},CASE {' '.join(conditions)}
        ELSE 'additional_source_version_or_scope_checks' END reason FROM chain GROUP BY {KEY}""").fetchall()
    con.execute(f"""CREATE TEMP TABLE annual_diagnostics AS SELECT s.*,
        CASE WHEN s.state='no_nomination' THEN f.reason END AS no_nomination_reason,
        CASE WHEN s.state='no_nomination' AND f.reason='no_accepted_printed_annual' THEN CASE
          WHEN first_pub IS NULL THEN 'no_regular_first_disclosure'
          WHEN EXISTS(SELECT 1 FROM old_decisions d WHERE (d.sid,d.part,d.term,d.pub)=(s.sid,s.part,s.term,s.first_pub)
               AND d.route='printed_current' AND d.carrier=d.part AND d.template='general_only')
            THEN 'previous_printed_candidate_did_not_pass'
          WHEN EXISTS(SELECT 1 FROM catalog_reports d JOIN traces t USING(id) WHERE
               (d.sid,d.part,d.pub)=(s.sid,s.part,s.first_pub) AND t.sha IS NOT NULL AND t.error IS NULL)
            THEN 'catalog_original_read_field_unverified'
          WHEN EXISTS(SELECT 1 FROM catalog_reports d JOIN traces t USING(id) WHERE
               (d.sid,d.part,d.pub)=(s.sid,s.part,s.first_pub)) THEN 'catalog_original_unreadable'
          WHEN EXISTS(SELECT 1 FROM catalog_reports d WHERE (d.sid,d.part,d.pub)=(s.sid,s.part,s.first_pub))
            THEN 'catalog_original_not_examined'
          ELSE 'no_regular_report_in_targeted_catalog_on_date' END END AS original_status,
        EXISTS(SELECT 1 FROM traces t WHERE t.sid=s.sid AND t.pub=s.first_pub AND t.sha IS NOT NULL
               AND t.error IS NULL) AS has_any_readable_file_on_first_day
        FROM stage s JOIN first_failure f USING({KEY});
        CREATE TEMP VIEW scope_keys AS SELECT 'all' AS pool,* FROM annual_diagnostics UNION ALL
            SELECT 'pilot' AS pool,* FROM annual_diagnostics WHERE pilot_days>0""").fetchall()
    wrong = con.execute("""SELECT count(*) FROM stage JOIN first_failure USING(sid,part,term,carrier)
        WHERE state='approved' AND reason<>'additional_source_version_or_scope_checks'
           OR state='rejected_only' AND (gate IS NULL OR contains(gate,'accepted'))""").fetchall()[0][0]
    if wrong:
        raise ValueError('Diagnostic stages disagree with published amounts or verdicts')


def aggregate(con):
    def counted(query):
        result = con.execute(query)
        cols = [v[0] for v in result.description]
        return [dict(zip(cols,row)) for row in result.fetchall()]
    return dict(
        unit='年度科目按发行人、上年年末、利润归属去重。载体科目额外区分当前主报告期。各表的行数不代表可恢复证券日。',
        annual_key_states=counted("""WITH dedup AS (SELECT pool,sid,part,term,min(CASE state WHEN 'approved' THEN 1
            WHEN 'rejected_only' THEN 2 ELSE 3 END) priority FROM scope_keys GROUP BY ALL)
            SELECT pool,CASE priority WHEN 1 THEN 'approved' WHEN 2 THEN 'rejected_only' ELSE 'no_nomination' END state,
            count(*) annual_field_keys FROM dedup GROUP BY 1,2 ORDER BY 1,2"""),
        carrier_key_states=counted('SELECT pool,state,count(*) carrier_field_keys FROM scope_keys GROUP BY 1,2 ORDER BY 1,2'),
        rejection_reasons=counted("""SELECT pool,gate,count(*) carrier_field_keys FROM scope_keys WHERE state='rejected_only'
            GROUP BY 1,2 ORDER BY 1,2"""),
        first_missing_evidence=counted("""SELECT pool,no_nomination_reason reason,count(*) carrier_field_keys
            FROM scope_keys WHERE state='no_nomination' GROUP BY 1,2 ORDER BY 1,2"""),
        missing_annual_original=counted("""SELECT pool,original_status,count(*) carrier_field_keys,
            count(DISTINCT(sid,part)) issuer_years,count_if(has_any_readable_file_on_first_day) with_readable_file_on_date
            FROM scope_keys WHERE original_status IS NOT NULL GROUP BY 1,2 ORDER BY 1,2"""))


def publish_diagnosis(settings,pins,structured_ref,output_root):
    reader = PublicationReader(settings)
    deps = dict(structured=structured_ref,v9_panel=pins['panel'],v9_evidence=pins['evidence'],directory=pins['directory'],
                filings=pins['filings'],engine=sha256(Path(__file__)))
    folder = Path(output_root)/'evidence_gaps'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':1,'memory_limit':'450MB'}) as con:
            prepare(con,reader,pins,structured_ref)
            diagnose(con)
            summary = dict(version='profit_pilot_evidence_gaps_v1',structured_sha256=structured_ref['sha256'],
                           v9_panel_sha256=pins['panel']['sha256'],v9_evidence_sha256=pins['evidence']['sha256'],
                           **aggregate(con))
            summary_path = out/'summary.json'
            summary_path.write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
            detail_path = out/'carrier_diagnostics.parquet'
            save(con,'FROM annual_diagnostics ORDER BY sid,part,term,carrier',detail_path)
            return dict(summary=summary_path,carrier_diagnostics=detail_path),dict(
                carrier_field_keys=con.execute('SELECT count(*) FROM annual_diagnostics').fetchall()[0][0])
    with exclusive_file_lock(settings.state/'profit-pilot-evidence-diagnosis.lock'):
        checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--structured-path',required=True,help='Frozen structured manifest relative to the warehouse')
    parser.add_argument('--structured-sha',required=True)
    args=parser.parse_args()
    settings=load_settings()
    print(json.dumps(publish_diagnosis(settings,read(RELEASE),dict(path=args.structured_path,sha256=args.structured_sha),
                                       settings.reports/'profit_pilot_v1')))
