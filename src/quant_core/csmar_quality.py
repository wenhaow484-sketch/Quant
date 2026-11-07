"""Audit the grain of local CSMAR exports without conditioning on future returns."""
from .csmar_source import ANN, DETAIL, FIELDS
from .lake import quote


def scalar(con, sql, args=()):
    return con.execute(sql, args).fetchone()[0]


def buckets(con, table, expr):
    return {str(k) if k is not None else '<NULL>': v for k, v in
            con.execute(f'SELECT {expr},count(*) FROM {table} GROUP BY 1 ORDER BY 1').fetchall()}


def amount(column):
    # Manual specifies N(22,4) yuan. Never round away an unexpected extra decimal.
    return (f"CASE WHEN regexp_full_match({column}, '[+-]?[0-9]+([.][0-9]{{1,4}})?') "
            f"THEN try_cast({column} AS DECIMAL(24,4)) END")


def iso_day(col):
    return f"CASE WHEN regexp_full_match({col}, '[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}') THEN try_cast({col} AS DATE) END"


def event_view(con):
    mapping = [(key, obj, code, name) for key, (_, obj, code, names) in FIELDS.items() for name in names]
    con.execute('CREATE TEMP TABLE subjects(field VARCHAR,obj VARCHAR,code VARCHAR,label VARCHAR)')
    con.executemany('INSERT INTO subjects VALUES (?,?,?,?)', mapping)
    con.execute(f"""CREATE TEMP VIEW ann_keys AS
        SELECT *,src_member||':'||src_start AS locator FROM {ANN}""")
    con.execute("""CREATE TEMP VIEW ann_ids AS SELECT AnnouncementID, count(*) n,
        first(Symbol) issuer, first(DeclareDate) AS notice_day, first(locator) locator
        FROM ann_keys WHERE AnnouncementID IS NOT NULL GROUP BY 1""")
    con.execute("""CREATE TEMP VIEW ann_names AS SELECT Symbol, DeclareDate, Title, count(*) n,
        first(AnnouncementID) aid, first(locator) locator, first(Accper) AS report_years
        FROM ann_keys WHERE Title IS NOT NULL GROUP BY 1,2,3""")
    con.execute(f"""CREATE TEMP VIEW csmar_events AS WITH typed AS (
      SELECT d.*, s.security_id,
        {iso_day('d.DeclareDate')} AS event_day, {iso_day('CorrectionAccouPeri')} AS stated_period,
        {iso_day('MisrepDisclosureDate')} AS original_notice_day,
        upper(StateTypeCode) AS state_role,
        CASE upper(StateTypeCode) WHEN 'A' THEN 'consolidated' WHEN 'C' THEN 'consolidated'
              WHEN 'B' THEN 'parent' WHEN 'D' THEN 'parent' END AS statement_scope,
        CASE WHEN upper(StateTypeCode) IN ('A','B') THEN 'closing'
             WHEN upper(StateTypeCode) IN ('C','D') THEN 'opening' END AS column_role,
        CASE WHEN upper(StateTypeCode) IN ('A','B') AND ReportObject='1'
             THEN {iso_day('CorrectionAccouPeri')} END AS candidate_balance_date,
        {amount('AmmoutBefore')} AS before_yuan, {amount('AdjustmentAmount')} AS adjustment_yuan,
        {amount('AmmoutAfter')} AS after_yuan,
        sub.field AS mapped_field,
        CASE WHEN sub.field IS NOT NULL THEN 'code_name_object_match'
             WHEN EXISTS (SELECT 1 FROM subjects m WHERE m.code=d.AccountingSubjectCode OR
                  (m.obj=d.ReportObject AND m.label=d.AccountingSubject)) THEN 'code_name_object_disagree'
             ELSE 'outside_core_mapping' END AS subject_mapping,
        CASE WHEN ids.n>1 THEN 'ambiguous_id'
             WHEN ids.n=1 AND (ids.issuer IS DISTINCT FROM d.Symbol OR ids.notice_day IS DISTINCT FROM d.DeclareDate)
                  THEN 'id_key_conflict'
             WHEN ids.n=1 THEN 'matched_id'
             WHEN a.n>1 THEN 'ambiguous_composite'
             WHEN a.n=1 AND d.AnnouncementID IS NOT NULL AND a.aid IS NOT NULL THEN 'different_ids'
             WHEN a.n=1 AND list_contains(string_split(replace(a.report_years,' ',''),','),d.CorrectionYear)
                  THEN 'matched_composite'
             WHEN a.n=1 THEN 'composite_year_unconfirmed'
             WHEN d.AnnouncementID IS NULL THEN 'missing_id_no_exact_match'
             ELSE 'id_not_in_announcements' END AS link_status,
        ids.locator id_locator, a.locator composite_locator
      FROM {DETAIL} d LEFT JOIN identity_map s ON s.symbol=d.Symbol
      LEFT JOIN subjects sub ON sub.obj=d.ReportObject AND sub.code=d.AccountingSubjectCode
                            AND sub.label=d.AccountingSubject
      LEFT JOIN ann_ids ids ON d.AnnouncementID=ids.AnnouncementID
      LEFT JOIN ann_names a ON d.Symbol=a.Symbol AND d.DeclareDate=a.DeclareDate AND d.Title=a.Title
    ) SELECT * EXCLUDE(id_locator,composite_locator),
       CASE link_status WHEN 'matched_id' THEN id_locator WHEN 'matched_composite' THEN composite_locator END ann_locator,
       after_yuan-before_yuan-adjustment_yuan AS residual_yuan,
       CASE WHEN (AmmoutBefore IS NOT NULL AND before_yuan IS NULL) OR
                      (AmmoutAfter IS NOT NULL AND after_yuan IS NULL) OR
                      (AdjustmentAmount IS NOT NULL AND adjustment_yuan IS NULL) THEN 'invalid_amount'
            WHEN before_yuan IS NULL AND after_yuan IS NULL THEN 'both_endpoints_missing'
            WHEN before_yuan IS NULL THEN 'before_missing' WHEN after_yuan IS NULL THEN 'after_missing'
            WHEN adjustment_yuan IS NULL THEN 'adjustment_missing'
            WHEN residual_yuan=0 THEN 'exact' WHEN abs(residual_yuan)<=0.0001 THEN 'within_display_precision'
            WHEN abs(residual_yuan)<=0.01 THEN 'difference_through_cent' ELSE 'difference_over_cent' END AS amount_status
       FROM typed""")


def duplicates(con, table, key):
    return dict(zip(('duplicate_keys', 'excess_rows'), con.execute(
        f'SELECT count(*),cast(coalesce(sum(n-1),0) AS BIGINT) FROM '
        f'(SELECT count(*) n FROM {table} GROUP BY {key} HAVING count(*)>1)').fetchone()))


def profile(con, table, columns):
    symbol = 'Symbol' if table in (ANN, DETAIL) else ('Stkcd' if 'Stkcd' in columns else None)
    missing = con.execute('SELECT '+','.join(f'count(*)-count("{c}")' for c in columns)+f' FROM {table}').fetchone()
    out = dict(rows=scalar(con, f'SELECT count(*) FROM {table}'), nulls=dict(zip(columns, missing)),
               parse=buckets(con, table, 'src_parse'))
    if symbol:
        out['symbols'] = scalar(con, f'SELECT count(distinct {symbol}) FROM {table}')
    if table in (ANN, DETAIL):
        lo, hi = con.execute(f'SELECT min({iso_day("DeclareDate")}),max({iso_day("DeclareDate")}) FROM {table}').fetchone()
        out['notice_dates'] = [str(lo) if lo else None, str(hi) if hi else None]
        bad_days = scalar(con, f'SELECT count(*) FROM {table} WHERE {iso_day("DeclareDate")} IS NULL')
        out['missing_or_invalid_notice_dates'] = bad_days
        out['identities'] = buckets(con, f'(SELECT m.security_id IS NOT NULL in_scope FROM {table} s '
                                    'LEFT JOIN identity_map m ON s.Symbol=m.symbol)', 'in_scope')
        out['exact_duplicates'] = duplicates(con, table, ','.join('"'+c+'"' for c in columns))
    if table == ANN:
        out['nonempty_id_duplicates'] = duplicates(con,
            f'(SELECT * FROM {ANN} WHERE AnnouncementID IS NOT NULL)', 'AnnouncementID')
        out['compound_key'] = duplicates(con, table, 'Symbol,DeclareDate,Title')
        out['flags'] = {c:buckets(con,table,c) for c in ('ISLagging','ISExposed','ISRegPenalties','ISAccountingFirmAudit')}
        years = con.execute(f"""SELECT min(y), max(y) FROM (SELECT trim(unnest(string_split(Accper,','))) y
            FROM {ANN}) WHERE regexp_full_match(y,'[0-9]{{4}}')""").fetchone()
        out['target_year_range'] = list(years)
    return out


def audit_events(con):
    key = 'Symbol,CorrectionAccouPeri,ReportObject,state_role,AccountingSubjectCode,DeclareDate'
    out = {col: buckets(con, 'events', col) for col in
           ('StateTypeCode','state_role','ReportObject','SubjectType','CorrectionDescription','ReportType',
            'ChgNum','link_status','amount_status','subject_mapping','column_role')}
    out['periods'] = [str(x) if x else None for x in con.execute(
        'SELECT min(stated_period), max(stated_period) FROM events').fetchone()]
    out['candidate_event_key'] = duplicates(con, 'events', key+',AnnouncementID,ChgNum,SubjectType')
    out['same_day_different_amount_groups'] = scalar(con, 'SELECT count(*) FROM (SELECT 1 FROM events '
        f'WHERE AccountingSubjectCode IS NOT NULL GROUP BY {key} HAVING count(distinct after_yuan)>1)')
    out['issues'] = {reason: scalar(con, f'SELECT count(*) FROM events WHERE {predicate}') for reason,predicate in {
        'missing_or_invalid_period':'stated_period IS NULL',
        'notice_before_period':'event_day < stated_period',
        'original_notice_after_correction':'original_notice_day > event_day',
        'original_notice_before_period':'original_notice_day < stated_period',
        'unknown_role':'column_role IS NULL',
        'adjustment_only':'before_yuan IS NULL AND after_yuan IS NULL AND adjustment_yuan IS NOT NULL',
        'affected_asset_rows':"SubjectType='2' AND mapped_field='total_assets'",
        'estimate_change':"CorrectionDescription='3'",
        'missing_subject_code':'AccountingSubjectCode IS NULL',
    }.items()}
    links = scalar(con, 'SELECT count(distinct ann_locator) FROM events')
    out['announcement_links'] = dict(referenced=links, without_detail=scalar(con, f'SELECT count(*) FROM {ANN}')-links)
    out['rows'] = scalar(con, 'SELECT count(*) FROM events')
    out['unlinked_by_notice_year'] = buckets(con,
        '(SELECT * FROM events WHERE ann_locator IS NULL)','year(event_day)')
    out['over_cent_by_cause'] = buckets(con,
        "(SELECT * FROM events WHERE amount_status='difference_over_cent')",'CorrectionDescription')
    if out['rows'] != scalar(con, f'SELECT count(*) FROM {DETAIL}'):
        raise ValueError('linkage changed correction-detail denominator')
    # Known issuers and deterministic stress selections are regression evidence only.
    out['known_cases'] = {}
    for symbol, period in [('002317','2020-12-31'),('601330','2018-12-31'),
                           ('600519','2018-12-31'),('601318','2023-12-31'),('300697','2025-09-30'),
                           ('600519','2022-12-31')]:
        where = f"Symbol={quote(symbol)} AND CorrectionAccouPeri={quote(period)}"
        out['known_cases'][symbol+'/'+period] = dict(
            detail_rows=scalar(con, 'SELECT count(*) FROM events WHERE '+where),
            asset_candidates=scalar(con, "SELECT count(*) FROM events WHERE "+where+
                                    " AND (AccountingSubjectCode='A001000000' OR AccountingSubject='资产总计')"),
            notices_in_package=scalar(con, f"SELECT count(*) FROM {ANN} WHERE Symbol=? AND "
                "list_contains(string_split(replace(Accper,' ',''),','),?)", [symbol,period[:4]]))
    out['stress_locators'] = {}
    for label, condition in {
        'multiple_corrections':f"EXISTS (SELECT 1 FROM (SELECT Symbol,CorrectionAccouPeri,AccountingSubjectCode,"
        "state_role FROM events WHERE mapped_field='total_assets' GROUP BY ALL HAVING count(distinct event_day)>1) g "
        "WHERE (g.Symbol,g.CorrectionAccouPeri,g.AccountingSubjectCode,g.state_role)="
        "(e.Symbol,e.CorrectionAccouPeri,e.AccountingSubjectCode,e.state_role))",
        'missing_original_day':'original_notice_day IS NULL',
        'opening_policy':"column_role='opening' AND CorrectionDescription='2'",
    }.items():
        row = con.execute('SELECT src_member,src_start FROM events e WHERE '+condition+
                          ' ORDER BY src_member,cast(src_start AS BIGINT) LIMIT 1').fetchone()
        out['stress_locators'][label] = list(row) if row else None
    return out
