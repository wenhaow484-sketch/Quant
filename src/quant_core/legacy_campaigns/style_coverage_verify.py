"""独立从冻结文件和月表检验同键、顺序、符号、公开日和逐项增减。"""
import duckdb

from ..csmar_financial import read
from ..style_cap_panel import PINS
from ..style_coverage_panel import FACTORS
from ..style_coverage_sources import bind
from ..style_review import StyleReview


def verify(settings,pins):
    v=StyleReview(settings)
    r=v.r
    panel=r.json(pins['panel'])
    prior=r.json(read(PINS)['panel'])
    if set(prior['months'])!=set(panel['months']) or len(panel['months'])!=70:
        raise ValueError('different frozen month set')
    qm=r.json(pins['coverage'])
    if qm['dependencies']['panel']!=pins['panel']:
        raise ValueError('different coverage release')
    refs={k:r.json(pins[k]) for k in ('sources','states','events')}
    for manifest in [qm,*refs.values()]:
        for ref in manifest['outputs'].values():
            r.file(ref)
    if 'priorities' in pins:
        priority=r.json(pins['priorities'])
        if priority['dependencies']['panel']!=pins['panel']:
            raise ValueError('priority ranking belongs to another panel')
        for ref in priority['outputs'].values():
            r.file(ref)
    r.json(r.json(pins['filings'])['facts'])
    with duckdb.connect(config={'threads':3,'memory_limit':'1700MB'}) as con:
        for name in ('ordinary_raw','evidence','financial_raw'):
            bind(con,name,[r.file(refs['sources']['outputs'][name])])
        disagreements,leaked=con.execute("""SELECT count_if(abs(p.amount::DOUBLE-b.final)>=0.005),
            count_if(abs(p.amount::DOUBLE-b.final)>=0.005 AND e.member IS NOT NULL)
            FROM ordinary_raw p JOIN financial_raw b ON b.term='parent_profit' AND b.period=p.period::DATE
            AND b.symbol=left(p.security_id,6) LEFT JOIN evidence e ON e.member=p.document AND e.term='ordinary_profit'
            AND e.security_id=p.security_id AND e.period=b.period WHERE p.mode='ordinary_profit'""").fetchall()[0]
        if not disagreements or leaked:
            raise ValueError(('unexplained ordinary-profit disagreement',disagreements,leaked))
        bind(con,'components',[r.file(refs['states']['outputs']['components'])])
        late=con.execute("""SELECT count_if(start_day>tick OR (old_amount IS NOT NULL AND old_public>=tick)
              OR (supplemental IS NOT NULL AND proof_public>=tick)) FROM components""").fetchall()[0][0]
        if late:
            raise ValueError(('late component',late))
        bind(con,'monthly',[r.file(qm['outputs']['monthly'])])
        total=eligible=0
        for m,ref in panel['months'].items():
            old=v.month(m)['raw_characteristics']
            cap=r.json(prior['months'][m])['outputs']['characteristics']
            month=r.json(ref)
            if month['dependencies']['v1_month']!=old or month['dependencies']['v2_month']!=cap:
                raise ValueError('different parent input')
            for name,source in [('f',old),('g',cap),('n',month['outputs']['characteristics'])]:
                con.read_parquet(str(r.file(source)),file_row_number=True).create_view(name,replace=True)
            checks=['n.file_row_number IS DISTINCT FROM f.file_row_number','n.ordinal IS DISTINCT FROM g.file_row_number',
                    'n.price_volume_valid IS DISTINCT FROM f.price_volume_valid','n.report_period IS DISTINCT FROM f.report_period',
                    'n.first_disclosure IS DISTINCT FROM f.first_disclosure','n.feature_available_at IS DISTINCT FROM f.feature_available_at',
                    'n.direct_cap IS DISTINCT FROM g.direct_cap','n.verified_book<0 AND n.bp>=0',
                    'n.ordinary_ttm<0 AND n.ep>=0','n.loss_flag IS DISTINCT FROM (n.loss_basis<0)',
                    'n.loss_basis=0 AND n.cash_profit IS NOT NULL',
                    'n.old_cash_profit IS NULL AND n.cash_profit IS NOT NULL AND n.cash_profit IS DISTINCT FROM n.cfo_basis/nullif(abs(n.loss_basis),0)',
                    'n.old_bp IS NULL AND n.bp IS NOT NULL AND n.bp IS DISTINCT FROM n.verified_book/nullif(n.verified_common,0)',
                    'n.ep IS NOT NULL AND n.ep IS DISTINCT FROM n.ordinary_ttm/nullif(n.verified_common,0)',
                    "n.old_size IS NULL AND n.size IS NOT NULL AND (n.cap_proof IS NULL OR NOT n.fresh OR n.verified_a<=0)",
                    "n.cap_proof='filing_A_shares_times_close' AND n.market_common IS NULL AND n.verified_common IS NOT NULL",
                    "n.cap_proof='quarter_liabilities_reconciled_direct' AND (n.quarter_public>=n.trade_date OR n.quarter_last<n.trade_date)",
                    "n.cap_proof LIKE 'filing_%' AND n.trade_date::DATE NOT BETWEEN n.event_start::DATE AND n.event_end::DATE"]
            for k in FACTORS:
                original=f'g.{k}' if k in ('size','bp') else ('f.profit_common/nullif(g.market_common,0)' if k=='ep' else f'f.{k}')
                checks.extend([f'n.old_{k} IS DISTINCT FROM {original}',
                               f'n.old_{k} IS NOT NULL AND n.old_{k} IS DISTINCT FROM n.{k}',
                               f'n.{k} IS NOT NULL AND NOT isfinite(n.{k})'])
                if k!='size':
                    checks.append(f'n.old_{k} IS NULL AND n.{k} IS NOT NULL AND n.on_time IS DISTINCT FROM true')
            counts=con.execute('SELECT count(*),count_if(n.price_volume_valid),'+','.join('count_if('+x+')' for x in checks)+
                               ' FROM f FULL JOIN g USING(security_id,stock_code,trade_date) FULL JOIN n USING(security_id,stock_code,trade_date)').fetchall()[0]
            bad=[(k,val) for k,val in zip(checks,counts[2:]) if val]
            if bad:
                raise ValueError((m,bad[:3]))
            total+=counts[0];eligible+=counts[1]
            expected=con.execute("SELECT factor,pool,after FROM monthly WHERE month=?",[m]).fetchall()
            for pool in ('all','price_volume'):
                actual=con.execute('SELECT '+','.join(f'count({f})' for f in FACTORS)+' FROM n'+
                                   (' WHERE price_volume_valid' if pool=='price_volume' else '')).fetchall()[0]
                if any((f,pool,k) not in expected for f,k in zip(FACTORS,actual)):
                    raise ValueError((m,pool,'monthly aggregate differs'))
        if (total,eligible)!=(6939945,6566854):
            raise ValueError(('frozen sample mismatch',total,eligible))
    return dict(months=70,candidates=total,price_volume=eligible,factors=8,late_components=late,
                ordinary_amount_disagreements=disagreements,admitted_disagreements=leaked,failed_checks=0)
