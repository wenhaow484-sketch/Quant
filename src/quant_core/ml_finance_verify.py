"""独立核验机器学习投影、较早报告期、披露时钟、季度拼接及旧版发布。"""
from datetime import date,timedelta
from decimal import Decimal
from math import isclose,log
from pathlib import Path

import duckdb

from .csmar_financial import read
from .infra.hashing import sha256
from .ml_finance_panel import FEATURE_NAMES
from .ml_finance_plan import FACTORS,POLICY,TTM_FACTORS,V3
from .replay_inputs import FrozenReader
from .style_coverage_sources import bind
from .style_panel import KEY


def real_cases(con,r,releases):
    """用本地原始 CSMAR 成员独立重算两例。终稿和原披露利润不同的年度取当时的更正前金额。"""
    catalog=r.json(releases['history']['dependencies']['catalog'])
    wide=r.json(catalog['dependencies']['wide'])
    for table in ('FS_Comins','FS_Combas'):
        bind(con,table,[r.file(p['parquet']) for p in wide['parts'][table].values()])
    bind(con,'case_events',[r.file(catalog['events'])])
    def amount(symbol,period,table,field):
        rows=con.execute(f"""SELECT {field},IfCorrect,DeclareDate FROM {table}
            WHERE Stkcd=? AND Accper=? AND Typrep='A'""",[symbol,period]).fetchall()
        if len(rows)!=1 or rows[0][0] is None:
            raise ValueError('case raw cell missing')
        value,flag,publication=rows[0]
        if flag=='0' and not publication:
            return Decimal(value)
        if symbol!='000078' or period!='2019-12-31' or publication!='2021-04-27':
            raise ValueError('unexpected correction in sampled financial statement')
        change=con.execute("""SELECT DISTINCT before_yuan,after_yuan FROM case_events WHERE security_id='000078.SZ'
            AND stated_period=DATE '2019-12-31' AND event_day=DATE '2021-04-27' AND state_role='A'
            AND AccountingSubjectCode=? AND link_status='matched_id' AND amount_status='exact'""",[field]).fetchall()
        if len(change)!=1 or Decimal(str(change[0][1]))!=Decimal(value) or change[0][0]==change[0][1]:
            raise ValueError('case year-end revision does not close')
        return Decimal(str(change[0][0]))
    m=r.json(releases['panel']['months']['2021-02'])
    bind(con,'case_audit',[r.file(m['outputs']['audit'])]);bind(con,'case_back',[r.file(m['outputs']['ttm_fallbacks'])])
    for code,period,prior,older in [('000078','2020-09-30','2019-09-30',False),('001872','2020-06-30','2019-06-30',True)]:
        sid=code+'.SZ'
        def profit(field):
            return amount(code,period,'FS_Comins',field)+amount(code,'2019-12-31','FS_Comins',field)-amount(code,prior,'FS_Comins',field)
        parent=profit('B002000101');consolidated=profit('B002000000')
        cap,e,roeq,roas=con.execute("""SELECT vendor_market_cap_cny,ep,parent_roe_ttm,roa_ttm FROM case_audit
            WHERE security_id=? AND trade_date::DATE=DATE '2021-02-01'""",[sid]).fetchall()[0]
        balance=lambda f:(amount(code,period,'FS_Combas',f)+amount(code,prior,'FS_Combas',f))/2
        expected=[float(parent)/cap,float(parent/balance('A003100000')),float(consolidated/balance('A001000000'))]
        if older:
            if (e,roeq,roas)!=(None,None,None):
                raise ValueError('fallback overwrote the recent incomplete report')
            actual=con.execute("""SELECT ep_back_value,parent_roe_ttm_back_value,roa_ttm_back_value,ep_age_days,ep_lag_days
                FROM case_back WHERE security_id=? AND trade_date::DATE=DATE '2021-02-01'""",[sid]).fetchall()[0]
            if actual[3:]!=(216,92):
                raise ValueError('wrong age for earlier report')
        else:
            actual=(e,roeq,roas)
        if not all(isclose(x,y,rel_tol=1e-11,abs_tol=1e-12) for x,y in zip(expected,actual)):
            raise ValueError(('independent company calculation',sid))
    bind(con,'case_audit',[r.file(r.json(releases['panel']['months']['2022-02'])['outputs']['audit'])])
    cap,size,old,scope=con.sql("""SELECT vendor_market_cap_cny,size,v3_size,share_scope_note FROM case_audit
        WHERE security_id='600030.SH' AND trade_date::DATE=DATE '2022-02-15'""").fetchall()[0]
    if scope!='mixed_share_classes' or not isclose(size,log(cap),rel_tol=1e-12) or isclose(size,old,rel_tol=1e-9):
        raise ValueError('mixed-class vendor quotation')


def verify(settings,pins):
    r=FrozenReader(settings)
    releases={k:r.json(pins[k]) for k in ('plan','history','periods','panel','coverage')}
    previous=r.json(read(V3)['panel'])
    engines={'plan':'plan','history':'history','periods':'periods','panel':'panel','coverage':'results'}
    if 'gaps' in pins:
        releases['gaps']=r.json(pins['gaps'])
        engines['gaps']='gaps'
        if any(releases['gaps']['dependencies'][k]!=pins[k] for k in ('panel','periods','history')):
            raise ValueError('gap summary belongs to another release')
    for k,m in releases.items():
        if m['dependencies']['engine']!=sha256(Path(__file__).with_name('ml_finance_'+engines[k]+'.py')):
            raise ValueError('wrong implementation for '+k)
        for ref in m.get('outputs',{}).values():
            r.file(ref)
    if (releases['plan']['dependencies']['panel']!=read(V3)['panel'] or
            releases['history']['dependencies']['plan']!=pins['plan'] or
            releases['periods']['dependencies']['history']!=pins['history'] or
            releases['panel']['dependencies']['periods']!=pins['periods'] or
            releases['coverage']['dependencies']['panel']!=pins['panel']):
        raise ValueError('broken dependency chain')
    if sorted(previous['months'])!=sorted(releases['panel']['months']) or len(previous['months'])!=70:
        raise ValueError('frozen months changed')
    total=eligible=0
    with duckdb.connect(config={'threads':3,'memory_limit':'1700MB'}) as con:
        for k in ('components','periods','roa_pairs'):
            bind(con,k,[r.file(releases['periods']['outputs'][k])])
        bind(con,'facts',[r.file(releases['history']['outputs']['facts'])])
        bind(con,'requested',[r.file(releases['plan']['outputs']['requested'])])
        if con.sql("SELECT count(*)-count(DISTINCT(security_id,part,term)) FROM requested").fetchall()[0][0]:
            raise ValueError('duplicate fundamental lookup')
        if any(con.sql("""SELECT count_if(pub>=tick OR starts>tick OR NOT compatible) FILTER(WHERE amount IS NOT NULL),
            count_if(tick<disclosed+1 OR tick-period>250 OR tick>through_day) FROM components""").fetchall()[0]):
            raise ValueError('component or report clock violation')
        for family in ('parent','net'):
            bad=con.sql(f"""SELECT count_if({family}_standard IS DISTINCT FROM CASE WHEN quarter(period)=4 THEN {family}0
                ELSE {family}0+{family}_fy-{family}4 END),count_if({family}_four<>{family}_standard),
                count_if({family}_four IS NOT NULL AND ({family}_q0 IS NULL OR {family}_q1 IS NULL OR
                {family}_q2 IS NULL OR {family}_q3 IS NULL)) FROM periods""").fetchall()[0]
            if any(bad):
                raise ValueError('inconsistent '+family+' TTM')
        vol=con.sql("""SELECT count_if(value IS DISTINCT FROM (value_a+value_b)/2 OR source_a=source_b)
            FROM roa_pairs WHERE route='two_published_roas'""").fetchall()[0][0]
        if vol:
            raise ValueError('independent source arithmetic')
        proof=r.json(releases['history']['dependencies']['moutai'])['original_cells']
        cells=sorted((date.fromisoformat(k['day']),float(k['amount_cny'])) for k in proof
                     if k['symbol']=='600519.SH' and k['quarter']=='2022q4' and k['field']=='net_profit')
        if len(cells)!=2 or cells[0][1]==cells[1][1]:
            raise ValueError('missing original/restated amounts')
        for t,expected in [(cells[0][0]+timedelta(days=1),cells[0][1]),(cells[1][0],cells[0][1]),
                           (cells[1][0]+timedelta(days=1),cells[1][1])]:
            got=con.execute("""SELECT amount FROM facts WHERE security_id='600519.SH' AND part=DATE '2022-12-31'
                AND term='profit' AND starts<=? ORDER BY starts DESC LIMIT 1""",[t]).fetchall()
            if not got or abs(got[0][0]-expected)>.005:
                raise ValueError(('restatement boundary',t))
        bind(con,'monthly',[r.file(releases['coverage']['outputs']['monthly'])])
        for month,ref in releases['panel']['months'].items():
            parent=r.json(previous['months'][month])['outputs']['characteristics']
            m=r.json(ref)
            if m['dependencies']['input']!=parent:
                raise ValueError('input hash differs for '+month)
            for view,ref in [('old',parent),('features',m['outputs']['model_features']),('aux',m['outputs']['ttm_fallbacks']),
                             ('audit',m['outputs']['audit'])]:
                con.read_parquet(str(r.file(ref)),file_row_number=True).create_view(view,replace=True)
            expected_cols=KEY.split(',')+['price_volume_valid',*FEATURE_NAMES.values(),'loss_flag','file_row_number']
            if con.table('features').columns!=expected_cols:
                raise ValueError('model projection changed')
            checks=['f.file_row_number IS DISTINCT FROM o.file_row_number','a.original_ordinal IS DISTINCT FROM o.file_row_number',
                    'b.file_row_number IS DISTINCT FROM o.file_row_number','a.file_row_number IS DISTINCT FROM o.file_row_number',
                    'f.price_volume_valid IS DISTINCT FROM o.price_volume_valid','a.report_period IS DISTINCT FROM o.report_period',
                    'a.vendor_market_cap_cny IS DISTINCT FROM o.direct_cap','a.first_disclosure IS DISTINCT FROM o.first_disclosure',
                    "a.size IS DISTINCT FROM ln(CASE WHEN isfinite(o.direct_cap) AND o.direct_cap>0 THEN o.direct_cap END)",
                    'a.bp IS DISTINCT FROM o.verified_book/a.usable_cap','a.ep IS DISTINCT FROM a.parent_amount/a.usable_cap',
                    'a.ep IS NOT NULL AND (a.first_disclosure IS NULL OR a.first_disclosure>=a.signal_day OR '
                    'a.signal_day-a.report_period NOT BETWEEN 0 AND 250)',
                    'a.net_ytd=0 AND a.cash_profit IS NOT NULL','f.loss_flag IS DISTINCT FROM (a.net_ytd<0)',
                    'a.prior_income_ytd=0 AND a.revenue_yoy IS NOT NULL']
            for k in FACTORS:
                checks.extend([f'f.{FEATURE_NAMES[k]} IS DISTINCT FROM a.{k}',f'a.v3_{k} IS DISTINCT FROM o.{k}',
                               f'a.{k} IS NOT NULL AND NOT isfinite(a.{k})'])
            for k in TTM_FACTORS:
                checks.extend([f'b.{k}_with_fallback IS DISTINCT FROM coalesce(a.{k},a.{k}_back_value)',
                               f'a.{k} IS NOT NULL AND a.{k}_back_value IS NOT NULL',
                               f'a.{k}_back_value IS NOT NULL AND (a.{k}_back_period>=a.report_period OR '
                               f'b.{k}_age_days NOT BETWEEN 0 AND 250 OR a.{k}_back_disclosed>=a.signal_day OR a.{k}_back_tick>a.signal_day)'])
                for i in (1,2):
                    left=f'a.h{i}_'
                    independent=(left+'parent_ttm/a.usable_cap' if k=='ep' else
                        '2*'+left+('parent_ttm' if k=='parent_roe_ttm' else 'net_ttm')+'/('+
                        left+('equity' if k=='parent_roe_ttm' else 'assets')+'+'+left+('equity_py' if k=='parent_roe_ttm' else 'assets_py')+')')
                    checks.append(f'a.{k}_offset={i} AND (a.{k}_back_period IS DISTINCT FROM {left}period OR '
                                  f'abs(a.{k}_back_value-({independent}))>1e-12 OR a.signal_day>{left}through_day)')
            for k,v in [('parent_roe_ttm','2*a.parent_amount/(a.eq_end+a.eq_prior)'),('roa_ttm','2*a.net_amount/(a.asset_end+a.asset_prior)')]:
                checks.append(f'a.formula_{k} IS NULL AND a.{k} IS NOT NULL AND a.pair_value IS NULL '
                              f'AND abs(a.{k}-({v}))>1e-10')
            q='SELECT count(*),count_if(f.price_volume_valid),'+','.join('count_if('+e+')' for e in checks)+(
                f' FROM old o FULL JOIN features f USING({KEY}) FULL JOIN aux b USING({KEY}) FULL JOIN audit a USING({KEY})')
            counts=con.sql(q).fetchall()[0]
            bad=[(e,n) for e,n in zip(checks,counts[2:]) if n]
            if bad or counts[0]!=m['statistics']['rows']:
                raise ValueError((month,bad,counts[0]))
            total+=counts[0];eligible+=counts[1]
            # 由精简的模型文件独立重算分母和共同覆盖。
            for pool in ('all','price_volume'):
                nums=con.sql('SELECT '+','.join('count('+v+')' for v in FEATURE_NAMES.values())+
                    ',coalesce(count_if('+ ' AND '.join(v+' IS NOT NULL' for v in list(FEATURE_NAMES.values())[:3])+'),0)'+
                    ',coalesce(count_if('+ ' AND '.join(v+' IS NOT NULL' for v in FEATURE_NAMES.values())+'),0) FROM features'+
                    (' WHERE price_volume_valid' if pool=='price_volume' else '')).fetchall()[0]
                recorded=dict(con.execute('SELECT factor,current FROM monthly WHERE pool=? AND month=?',[pool,month]).fetchall())
                if any(recorded[k]!=n for k,n in zip((*FACTORS,'market_three','all_eight'),nums)):
                    raise ValueError(('coverage from model parquet',month,pool))
        real_cases(con,r,releases)
    if (total,eligible)!=(6939945,6566854):
        raise ValueError((total,eligible))
    return dict(months=70,rows=total,price_volume=eligible,frozen_hashes=True,restatement_clocks=3,company_checks=3,failed=0)
