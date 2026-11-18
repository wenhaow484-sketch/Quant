"""Independently compare the saved patches to their evidence and the full frozen populations."""
from pathlib import Path

import duckdb

from .annual_recovery_verify import FORMULAS as ANNUAL_FORMULAS, KEY, bind_month, reject
from .annual_recovery_queue import RELEASE as ANNUAL
from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import CONNECT, bind_ref, read
from .ml_finance_panel import FEATURE_NAMES
from .published_experiments import PublicationReader
from .style_panel import save
from .target_recovery_queue import NAME, parent_months
from .target_recovery_panel import FIELD_GROUPS, FIELDS, PROOF_COLUMNS, pivot_fields, read_evidence


def check_field_amounts(con, reader, sources):
    reject(con, """SELECT 1 FROM proof_profit WHERE current_amount IS NULL OR
        (month(report_period)<>12 AND (fy_amount IS NULL OR prior_amount IS NULL)) OR
        abs(new_value-(CASE WHEN month(report_period)=12 THEN current_amount
                            ELSE current_amount+fy_amount-prior_amount END))>0.005""",
        'TTM differs from its three dated cumulative amounts')
    bind_ref(con,reader,'book_candidates',reader.json(sources['book'])['outputs']['candidates'])
    reject(con, """SELECT 1 FROM proof_book p JOIN target_days d USING(month_key,ord)
        WHERE NOT EXISTS(SELECT 1 FROM book_candidates b WHERE b.sid=p.security_id AND b.part=p.report_period
            AND b.pub<p.trade_date AND (b.last_day IS NULL OR p.trade_date<=b.last_day)
            AND b.ordinary=p.new_value AND contains(p.witness,b.witness)
            AND (b.route='previously_verified_ordinary_equity' OR (b.parent=d.parent_equity_end_cny::DECIMAL(32,2)
                 AND b.ordinary+b.nonordinary=b.parent AND b.nonordinary>=0)))""",
        'Ordinary equity does not reconcile with an accepted dated source')
    reject(con, """SELECT 1 FROM proof_revenue WHERE part IS DISTINCT FROM
        (CASE WHEN field IN ('prior_revenue_ytd_cny','parent_equity_prior_end_cny','assets_prior_end_cny')
        THEN last_day(report_period-INTERVAL '1 year') ELSE report_period END)
        OR carrier<part OR pub<carrier OR template<>'general_only'""",
        'Financial amount belongs to the wrong comparative date or statement')


def compare(con, left, right, message):
    reject(con, f'(SELECT * FROM {left} EXCEPT ALL SELECT * FROM {right}) UNION ALL '
           f'(SELECT * FROM {right} EXCEPT ALL SELECT * FROM {left})', message)


def audit_month(con, reader, month, refs, manifest):
    bind_month(con, reader, *refs)
    for k in ('amount_changes','factor_changes'):
        bind_ref(con, reader, k, manifest['outputs'][k])
    con.execute('CREATE OR REPLACE TEMP TABLE expected_patch AS SELECT '+PROOF_COLUMNS+
                ' FROM all_proofs WHERE month_key=?', [month]).fetchall()
    compare(con,'expected_patch','amount_changes','Saved amounts do not match frozen evidence')
    reject(con,'SELECT 1 FROM factor_changes GROUP BY ord,factor HAVING count(*)>1','Duplicate factor')
    pivot_fields(con,'money_after','annual_money','amount_changes','field',{k:k for k in FIELDS})
    cases = ' '.join(f"WHEN '{f}' THEN b.{col}" for f,col in FEATURE_NAMES.items())
    oldgaps = f"""SELECT g.*,m.parent_profit_ttm_cny AS par,m.consolidated_profit_ttm_cny AS net,
        m.assets_end_cny AS assets,m.assets_prior_end_cny AS assets_py,m.parent_equity_end_cny AS eq,
        m.parent_equity_prior_end_cny AS eq_py,m.revenue_ytd_cny AS inc,m.prior_revenue_ytd_cny AS inc_py,
        m.vendor_positive_market_cap_cny AS cap,m.ordinary_book_cny AS book
        FROM remaining g JOIN money_after m USING({KEY})
        JOIN annual_features b USING({KEY}) WHERE g.month_key=? AND CASE g.factor {cases} END IS NULL"""
    con.execute('CREATE OR REPLACE TEMP TABLE oldgaps AS '+oldgaps,[month]).fetchall()
    # Independent formula reconstruction on the actual changed input keys.
    expressions = []
    for f in ('bp','ep','parent_roe_ttm','roa_ttm','revenue_yoy'):
        a,b = ANNUAL_FORMULAS[f]
        expressions.append(f"WHEN '{f}' THEN ({a})/nullif(({b}),0)")
    check = 'CASE p.factor '+' '.join(expressions)+' END'
    reject(con,f"""SELECT 1 FROM factor_changes p LEFT JOIN money_after m USING({KEY},report_period)
        LEFT JOIN oldgaps g USING({KEY},report_period,factor) WHERE m.ord IS NULL OR g.ord IS NULL
        OR NOT coalesce(isfinite(p.new_value) AND isfinite({check}),false)
        OR abs(p.new_value-({check}))>1e-12*greatest(1,abs(p.new_value))""",
        'Published factor formula or old-null key differs')
    # Every target gap having both usable inputs must have exactly one factor update.
    expected = """SELECT g.ord,g.factor FROM oldgaps g JOIN target_days t USING(month_key,ord)
        WHERE CASE g.factor WHEN 'ep' THEN par IS NOT NULL AND cap>0
          WHEN 'bp' THEN book IS NOT NULL AND cap>0
          WHEN 'parent_roe_ttm' THEN par IS NOT NULL AND eq>0 AND eq_py>0
          WHEN 'roa_ttm' THEN net IS NOT NULL AND assets>0 AND assets_py>0
          WHEN 'revenue_yoy' THEN inc IS NOT NULL AND inc_py<>0 ELSE false END"""
    con.execute('CREATE OR REPLACE TEMP VIEW expected_factors AS '+expected).fetchall()
    con.execute('CREATE OR REPLACE TEMP VIEW saved_factors AS SELECT ord,factor FROM factor_changes').fetchall()
    compare(con,'expected_factors','saved_factors','Eligible completed formula omitted or unsupported factor admitted')
    # Reclassify only affected days; keep the previous release reasons everywhere else.
    con.execute("""CREATE OR REPLACE TEMP TABLE residual_month AS SELECT g.* EXCLUDE(par,net,assets,assets_py,eq,eq_py,inc,inc_py,cap,book)
          REPLACE(CASE WHEN t.cohort IS NULL THEN g.reason
          WHEN g.factor='parent_roe_ttm' AND (eq<=0 OR eq_py<=0) THEN 'nonpositive_equity'
          WHEN g.factor='parent_roe_ttm' AND par IS NOT NULL AND (eq IS NULL OR eq_py IS NULL) THEN 'equity_endpoint_missing'
          WHEN g.factor='roa_ttm' AND (assets<=0 OR assets_py<=0) THEN 'nonpositive_assets'
          WHEN g.factor='roa_ttm' AND net IS NOT NULL AND (assets IS NULL OR assets_py IS NULL) THEN 'asset_endpoint_missing'
          WHEN g.factor='revenue_yoy' AND inc_py=0 THEN 'zero_revenue_base'
          WHEN g.factor='revenue_yoy' AND inc IS NULL THEN 'current_revenue_missing'
          WHEN g.factor='revenue_yoy' AND inc_py IS NULL THEN 'prior_revenue_missing'
          ELSE g.reason END AS reason)
        FROM oldgaps g LEFT JOIN target_days t USING(month_key,ord)
        ANTI JOIN factor_changes p USING(ord,factor)""").fetchall()


def quality_checks(settings, pins):
    reader = PublicationReader(settings)
    annual = read(ANNUAL)
    panel = reader.json(pins['panel'])
    sources = {k:pins[k] for k in FIELD_GROUPS}
    if (panel['dependencies']['annual']!=annual['panel'] or panel['dependencies']['sources']!=sources
            or panel['dependencies']['queue']!=pins['queue'] or panel['dependencies']['quality']!=annual['quality']):
        raise ValueError('Supplement dependencies differ from the release')
    deps = dict(panel=pins['panel'], engine=sha256(Path(__file__)))
    folder = settings.reports/NAME/'quality'/fingerprint(deps)

    def produce(out):
        with duckdb.connect(config=CONNECT) as con:
            read_evidence(con, reader, pins['queue'], sources)
            check_field_amounts(con, reader, sources)
            bind_ref(con, reader, 'remaining', reader.json(annual['quality'])['outputs']['remaining'])
            monthly_index = reader.json(panel['outputs']['months'])
            summaries = reader.json(panel['outputs']['summary'])['coverage']
            reader.file(panel['outputs']['monthly'])
            months = parent_months(reader)
            if set(monthly_index)!=set(months) or len(months)!=70:
                raise ValueError('Different trading months')
            for i,(mo,refs) in enumerate(sorted(months.items())):
                manifest = reader.json(monthly_index[mo])
                if manifest['dependencies'] != dict(run=fingerprint(panel['dependencies']),month=mo,parent=refs[2]):
                    raise ValueError('Mismatched month or parent')
                audit_month(con,reader,mo,refs,manifest)
                con.execute(('CREATE TEMP TABLE residual AS ' if i==0 else 'INSERT INTO residual ')+'FROM residual_month').fetchall()
                totals = manifest['statistics']['coverage']
                for pool, cond in (('price_volume','WHERE price_volume_valid'),('all','')):
                    den = con.execute('SELECT count(*) FROM annual_features '+cond).fetchall()[0][0]
                    missing = dict(con.execute('SELECT factor,count(*) FROM residual_month '+cond+' GROUP BY factor').fetchall())
                    missing['all_eight'] = con.execute('SELECT count(DISTINCT ord) FROM residual_month '+cond).fetchall()[0][0]
                    if any((v['denominator'],v['after'])!=(den,den-missing.get(v['factor'],0))
                           for v in totals if v['pool']==pool):
                        raise ValueError('Remaining cells do not reconcile in '+mo)
            combo = """SELECT t.cohort,t.month_key,t.ord,t.price_volume_valid,count(r.factor) AS n,
                len(string_split(t.missing,',')) AS old_n FROM target_days t LEFT JOIN residual r
                USING(month_key,ord) GROUP BY ALL"""
            con.execute('CREATE TEMP TABLE outcome AS '+combo).fetchall()
            by_cohort = []
            reasons = []
            for pool,cond in (('price_volume','WHERE price_volume_valid'),('all','')):
                for cohort,n,changed,complete in con.execute('SELECT cohort,count(*),count_if(n<old_n),count_if(n=0) '
                        'FROM outcome '+cond+' GROUP BY cohort ORDER BY cohort').fetchall():
                    by_cohort.append(dict(pool=pool,cohort=cohort,days=n,any_added=changed,joint_added=complete))
                for factor,reason,n in con.execute('SELECT factor,reason,count(*) FROM residual '+cond+
                        ' GROUP BY ALL ORDER BY factor,count(*) DESC,reason').fetchall():
                    reasons.append(dict(pool=pool,factor=factor,reason=reason,days=n))
                joint = next(v for v in summaries if v['pool']==pool and v['factor']=='all_eight')
                if sum(x['joint_added'] for x in by_cohort if x['pool']==pool)!=joint['added']:
                    raise ValueError('Cohort intersection reconciliation failed')
            result = dict(cohorts=by_cohort,remaining_reasons=reasons,
                          eligible_remaining_issuers=con.execute('SELECT count(DISTINCT security_id) FROM residual WHERE price_volume_valid').fetchall()[0][0])
            # Count days once when the same balance sheet can finish both ratios.
            endpoint_days = con.execute("""WITH gaps AS (
                SELECT month_key,ord,security_id,report_period FROM residual WHERE price_volume_valid
                GROUP BY ALL HAVING count(*)=2
                  AND count_if(factor='parent_roe_ttm' AND reason='equity_endpoint_missing')=1
                  AND count_if(factor='roa_ttm' AND reason='asset_endpoint_missing')=1)
                SELECT count(*),count(DISTINCT security_id),count(DISTINCT(security_id,report_period)) FROM gaps""").fetchone()
            result['only_roe_roa_endpoints'] = dict(zip(('eligible_days','issuers','main_periods'), endpoint_days))
            paths = {'residual':out/'remaining.parquet','audit':out/'audit.json'}
            save(con,'FROM residual ORDER BY month_key,ord,factor',paths['residual'])
            json_new(paths['audit'],result)
            return paths, dict(months=70, approved_amounts=con.execute('SELECT count(*) FROM all_proofs').fetchall()[0][0])
    if (folder/'manifest.json').is_file():
        manifest = reader.json(file_reference(settings,folder/'manifest.json'))
        if manifest['dependencies']!=deps:
            raise ValueError('Different audit dependencies')
        for ref in manifest['outputs'].values():
            reader.file(ref)
    else:
        with exclusive_file_lock(settings.state/(NAME+'-quality.lock')):
            checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')


def verify_release(settings,pins):
    reader = PublicationReader(settings)
    if not pins.get('published') or quality_checks(settings,pins)!=pins['quality']:
        raise ValueError('Verification is not bound to this supplement')
    panel = reader.json(pins['panel'])
    for m in reader.json(panel['outputs']['months']).values():
        for ref in reader.json(m)['outputs'].values():
            reader.file(ref)
    for k in ('queue',*FIELD_GROUPS,'panel','quality'):
        for ref in reader.json(pins[k])['outputs'].values():
            reader.file(ref)
    return {'verified':True,'months':70,'panel':pins['panel']['sha256'],'quality':pins['quality']['sha256']}
