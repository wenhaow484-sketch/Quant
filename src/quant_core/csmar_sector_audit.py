"""Local source and comparative controls for the specialist financial releases."""
from datetime import date, timedelta

from .csmar_indicator_library import local_stamp, rows
from .csmar_indicator_pit import Unavailable
from .csmar_sector_statements import visible_main


def audit_sources(book):
    con = book.lib.con
    quarter = "strftime(EndDate::DATE,'%m-%d') IN ('03-31','06-30','09-30','12-31')"
    tables, windows, cash = {}, [], []
    for kind, spec in book.policy['templates'].items():
        prefix = spec['prefix']
        for suffix in ('bas','ins','scfd','scfi'):
            table = prefix+suffix
            totals = rows(con,f"""SELECT count(*) n,count_if({quarter}) AS quarter_rows,
                count_if(strftime(EndDate::DATE,'%m-%d')='01-01') openings,
                count_if(IfCorrect='1') correction_flag_rows,count_if(contains(DeclareDate,',')) multiple_dates,
                min(Stkcd) first_symbol,max(Stkcd) last_symbol FROM {table}""",[])[0]
            dates = rows(con,f"""SELECT max(try_cast(trim(d) AS DATE)) last_correction,
                 count_if(try_cast(trim(d) AS DATE)>?) dates_after_cutoff,
                 count_if(trim(d)!='' AND try_cast(trim(d) AS DATE) IS NULL) invalid_dates
                 FROM {table},unnest(string_split(DeclareDate,',')) AS dates(d)""",[book.lib.through])[0]
            tables[table] = dict(**totals,**dates,other_dates=totals['n']-totals['quarter_rows']-(totals['openings'] or 0))
        for term,(suffix,field,_,_) in book.policy['terms'].items():
            # Old total is only a vintage diagnostic for sector revenue, never a definition crosswalk.
            generic = 'FS_Com'+suffix
            oldfield = field if term=='reported_revenue' else book.lib.policy['terms'][term][1]
            audit = rows(con,f"""WITH older AS (SELECT Stkcd,Accper,count(*) n,
                    min(try_cast({oldfield} AS DECIMAL(28,2))) v,min(IfCorrect) corr,min(DeclareDate) revised
                    FROM {generic} WHERE Typrep='A' GROUP BY 1,2),
                compared AS (SELECT o.n,o.v AS old_value,try_cast(s.{field} AS DECIMAL(28,2)) AS new_value,
                    (s.IfCorrect IS DISTINCT FROM o.corr OR s.DeclareDate IS DISTINCT FROM o.revised) flag_change
                    FROM {prefix+suffix} s LEFT JOIN older o ON s.Stkcd=o.Stkcd AND s.EndDate=o.Accper
                    WHERE s.Typrep='A' AND {quarter})
                SELECT count(*) n,count_if(n IS NULL) no_old_row,count_if(n>1) duplicate_old_row,
                    count_if(new_value IS NULL) no_sector_amount,count_if(n=1 AND old_value IS NULL) no_old_amount,
                    count_if(n=1 AND new_value=old_value) amounts_match,
                    count_if(n=1 AND new_value!=old_value) amounts_differ,count_if(n=1 AND flag_change) flags_differ
                    FROM compared""",[])[0]
            windows.append(dict(template=kind,term=term,**audit))
        cash.append(dict(template=kind,**rows(con,f"""SELECT count(*) matched,
                 count_if(d.C001000000 IS NULL OR i.D000100000 IS NULL) missing_amount,
                 count_if(d.C001000000::DECIMAL(28,2)!=i.D000100000::DECIMAL(28,2)) different
                 FROM {prefix}scfd d JOIN {prefix}scfi i USING(Stkcd,EndDate,Typrep,InstitutionID)
                 WHERE d.Typrep='A' AND {quarter}""",[])[0]))
    return dict(tables=tables,window_checks=windows,direct_indirect=cash)


def audit_controls(book):
    specs = [s for s in book.lib.specs.values() if s['role']=='primary']
    cases = []
    for security,control in book.policy['revenue_controls'].items():
        issuer = book.lib.issuer(security)
        day = date.fromisoformat(control['day'])
        stamp = local_stamp(str(day+timedelta(days=1))+'T00:00:00+08:00')
        p = visible_main(issuer,stamp,book.policy)
        if str(p)!=control['period']:
            raise ValueError('control announcement not linked to the latest periodic statement')
        symbol = book.lib.identities(security)[0][0][:6]
        readings = {s['id'].split('.')[-1]:book.formula(issuer,symbol,control['template'],s,p,stamp) for s in specs}
        for col in ('F011201A','F060101B'):
            if readings[col]['status']!='dated_filing_components':
                raise ValueError('same-report filing calibration failed: '+security+' '+col)
        raw = [r for r in issuer.data['FI_T8'][p] if r['Typrep']=='A' and r['Source']=='0']
        cases.append(dict(security=security,at=stamp.isoformat(),period=str(p),template=control['template'],
                          native_revenue_growth=raw[0]['F081603B'] if len(raw)==1 else None,
                          native_status='periodic_consolidated_export',source=control,project=readings))
    rev=book.policy['known_revision']
    issuer=book.lib.issuer(rev['security'])
    p=date.fromisoformat(rev['period'])
    replay=[]
    for when in (rev['first'],str(date.fromisoformat(rev['first'])+timedelta(days=1)),
                 rev['revised'],str(date.fromisoformat(rev['revised'])+timedelta(days=1))):
        stamp=local_stamp(when+'T00:00:00+08:00')
        try:
            old=issuer.term(rev['term'],p,stamp)
            new=book.revision_term(issuer,rev['term'],p,stamp)
            replay.append(dict(at=str(stamp),old=old,new=new))
        except Unavailable as exc:
            replay.append(dict(at=str(stamp),status=str(exc)))
    return dict(cases=cases,revision_replay=replay)
