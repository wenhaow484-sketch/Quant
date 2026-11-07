"""Read explicit release files only. Export-day metadata never becomes a historical feature."""
from datetime import date

import duckdb
import pandas as pd

from .csmar_financial import check, identity_view
from .csmar_pit import blocked, parse_day, reconstruct
from .csmar_source import FIELDS
from .financial_factors import available_time
from .replay_inputs import FrozenReader


def query_asof(settings, manifest_path, security, period, field, at):
    stamp = pd.Timestamp(at)
    if stamp.tzinfo is None or field not in FIELDS or not isinstance(period,date):
        raise ValueError('use a decision timestamp with timezone, a reporting date and a registered field')
    manifest, quality = check(settings,manifest_path)
    reader = FrozenReader(settings)
    table,obj,native,names = FIELDS[field]
    source = manifest['dependencies']['source']
    missing = []
    if table not in manifest['tables']:
        missing.append('missing_'+table)
    mapping = source['date_mapping']
    if not mapping or mapping['table'] not in manifest['tables']:
        missing.append('missing_actual_first_disclosure')
    if 'events' not in manifest['derived']:
        missing.append('missing_correction_event_sources')
    result = dict(release=manifest['id'],security=security,period=period.isoformat(),field=field,
                  at=stamp.isoformat(),time_evidence='historical_reconstruction',model_admission=False)
    with duckdb.connect() as con:
        identity_view(con,reader.file(manifest['dependencies']['identity_scope']))
        ids = con.execute('SELECT DISTINCT security_id FROM frozen_scope WHERE stock_code=? OR security_id=?',
                          [security,security]).fetchall()
        if len(ids)!=1:
            return result | blocked('unknown_or_ambiguous_frozen_identity')
        sid = ids[0][0]
        result['security_id'] = sid
        rows = []
        if 'events' in manifest['derived']:
            rows = con.execute("""SELECT event_day, original_notice_day, before_yuan,after_yuan,
                mapped_field, column_role,statement_scope,CorrectionDescription,link_status,amount_status,
                src_member,src_start FROM read_parquet(?) WHERE security_id=? AND stated_period=?
                AND (AccountingSubjectCode=? OR (ReportObject=? AND AccountingSubject IN (SELECT unnest(?))))
                AND (state_role IS NULL OR state_role NOT IN ('B','D')) ORDER BY event_day,src_member,src_start""",
                [str(reader.file(manifest['derived']['events'])),sid,period,native,obj,list(names)]).fetchall()
        result['visible_correction_evidence'] = [
            dict(day=str(r[0]),role=r[5],subject_verified=r[4]==field,source_member=r[10],source_offset=r[11])
            for r in rows if r[0] and available_time(r[0])<=stamp]
        if missing:
            return result | blocked(*missing)
        if 'latest_corrected' not in manifest['derived']:
            return result | blocked('missing_final_statement_fields')
        latest = con.execute("""SELECT exported_value,period_role,IfCorrect,DeclareDate,src_member,src_start
             FROM read_parquet(?) WHERE security_id=? AND Accper=? AND Typrep='A' AND field=?""",
             [str(reader.file(manifest['derived']['latest_corrected'])),sid,period.isoformat(),field]).fetchall()
        if len(latest)!=1:
            return result | blocked('missing_or_multiple_final_cells')
        value, role, flag, dates, member, offset = latest[0]
        if role not in ('closing','year_to_date_candidate'):
            return result | blocked('opening_or_unknown_period')
        con.read_parquet([str(reader.file(r)) for r in manifest['tables'][mapping['table']]],
                         union_by_name=True).create_view('publication')
        # All identifiers were matched to the archived CSV header at ingest.
        predicates = [f'p."{key}"=?' for key in mapping['filters']]
        extra = ''.join(' AND '+p for p in predicates)
        days = con.execute(f"""SELECT DISTINCT p."{mapping['actual_first_date']}" FROM publication p
          JOIN identity_map i ON i.symbol=p."{mapping['symbol']}" WHERE i.security_id=?
          AND p."{mapping['period']}"=? {extra}""", [sid,period.isoformat(),*mapping['filters'].values()]).fetchall()
        if len(days)!=1 or not parse_day(days[0][0]):
            return result | blocked('missing_or_ambiguous_actual_first_disclosure')
        first = parse_day(days[0][0])
        if stamp < available_time(first):
            return result | blocked('before_first_disclosure')
        # 样本的金额、币种、金融/普通报表和累计口径须另有与文件摘要绑定的认可范围。
        admission = mapping.get('statement_evidence',{}).get(table,{})
        if (member not in admission.get('csv_sha256',[]) or sid not in admission.get('security_ids',[])
                or admission.get('basis') != ('closing' if obj=='1' else 'year_to_date')
                or admission.get('currency')!='CNY' or not admission.get('evidence_sha256')
                or admission['evidence_sha256'] not in {r['sha256'] for r in manifest['archived'].values()}):
            return result | blocked('unverified_statement_basis')
        changes = []
        for day, original, before, after, mapped, side, scope, cause, link, amount_status, sha, pos in rows:
            if side=='opening':
                continue
            compatible = (mapped==field and side=='closing' and scope=='consolidated' and cause=='1'
                and link in ('matched_id','matched_composite') and (original is None or original==first)
                and amount_status in ('exact','within_display_precision','adjustment_missing'))
            changes.append(dict(day=day,before=before,after=after,compatible=compatible))
        notice_days = [parse_day(s.strip()) for s in str(dates or '').split(',') if s.strip()]
        if None in notice_days:
            return result | blocked('invalid_correction_dates')
        status = reconstruct(period=period,at=stamp,latest=value,first_day=first,changes=changes,
            amount_basis='comparable_closing_or_ytd',correction_dates=notice_days,
            supplier_no_change=flag is not None and flag==admission.get('documented_no_correction_token'))
        return result | status
