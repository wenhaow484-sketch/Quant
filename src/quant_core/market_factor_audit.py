"""Compare historical market releases with the independently frozen per-security values."""
from pathlib import Path

import duckdb

from .csmar_diagnostic_inputs import DiagnosticInputs
from .market_factor_store import current_market
from .market_factor_values import FACTORS
from .infra.publication import PublicationReader
from .published_experiments import research_sources


def check_month(reader, con, month, part):
    data = reader.file(part['data'])
    reader.file(part['inputs'])
    detail = reader.json(part['quality'])
    totals = {k:{} for k in FACTORS}
    seen = set()
    for row in detail['daily']:
        pair = row['trade_date'],row['factor']
        if pair in seen or sum(row['reasons'].values())!=row['eligible'] or row['valid']!=row['reasons'].get('valid',0):
            raise ValueError('invalid_market_daily_coverage')
        seen.add(pair)
        counts = totals[row['factor']]
        for reason,count in row['reasons'].items():
            counts[reason] = counts.get(reason,0)+count
    if (detail['period']!=month or seen!={(d,k) for d in part['calendar'] for k in FACTORS} or
            any(totals[k]!=part['summary'][k]['reasons'] or sum(totals[k].values())!=part['eligible'] for k in FACTORS)):
        raise ValueError('market_daily_monthly_coverage_disagreement')
    columns = ','.join(f"count_if(entry_candidate and {k} is not null)" for k in FACTORS)
    result = con.execute('select count(*),count(distinct (security_id,trade_date)),count_if(entry_candidate),'+columns+
                         ' from read_parquet(?)',[str(data)]).fetchall()[0]
    if result!=(part['rows'],part['rows'],part['eligible'],*(part['summary'][k]['valid'] for k in FACTORS)):
        raise ValueError('market_month_data_coverage_disagreement')
    return data


def compare(con, current, old, factors, warmup=None):
    cols = []
    for key in factors:
        cutoff = warmup[key] if warmup else '1900-01-01'
        cols.extend([f'count_if(m.{key} is not null and f.{key} is not null)',
                     f'count_if(m.{key} is not null and f.{key} is null)',
                     f'count_if(m.{key} is null and f.{key} is not null)',f'max(abs(m.{key}-f.{key}))',
                     f"count_if(m.{key} is not null and f.{key} is null and m.trade_date>=date '{cutoff}')"])
    values = con.execute('''select count(*),count_if(m.stock_code is null or f.stock_code is null),'''
                         +','.join(cols)+''' from read_parquet(?) m full join ('''+old+
                         ''') f using(stock_code,security_id,trade_date)''',[str(current)]).fetchall()[0]
    if values[1]:
        raise ValueError('market_reference_security_day_key_mismatch')
    return dict(rows=values[0],values={key:dict(zip(('common','added','lost','max_difference','added_after_warmup'),
                     values[2+5*i:7+5*i],strict=True)) for i,key in enumerate(factors)})


def compare_frozen(settings):
    ref, market = current_market(settings)
    if not market:
        raise ValueError('market_release_missing')
    old = DiagnosticInputs(settings,research_sources()['price_volume_v1']['comparison'])
    sessions = old.calendar[old.calendar.strftime('%Y-%m').isin(old.marts)]
    warmup = {k:sessions[h].date().isoformat() for k,h in zip(FACTORS,(5,10,20,20,24),strict=True)}
    reader = PublicationReader(settings)
    result = {}
    with duckdb.connect(config={'threads':2}) as con:
        for period,part in market['months'].items():
            path = check_month(reader,con,period,part)
            if period in old.marts:
                mart = old.reader.file(old.reader.json(old.marts[period])['partition'])
                extra = old.reader.file(old.extras[period][1]['partition'])
                con.read_parquet(str(mart)).create_view('old_mart',replace=True)
                con.read_parquet(str(extra)).create_view('old_extra',replace=True)
                result[period] = compare(con,path,'''select m.stock_code,m.security_id,m.trade_date,
                    m.mom_5,m.mom_10,m.mom_20,f.realized_vol_20,f.amount_ratio_5_20 from old_mart m
                    join old_extra f using(security_id,stock_code,trade_date)''',FACTORS,warmup)
            elif period in market['sources']['windows']:
                window = reader.json(market['sources']['windows'][period])
                selection = window['features']
                manifest = reader.json(selection['manifest'])
                base = Path(selection['manifest']['path']).parent.parent
                rows = [r for r in manifest['files'] if r['table']=='dataset']
                if len(rows)!=1:
                    raise ValueError('ambiguous_early_window')
                other = reader.file(dict(path=(base/rows[0]['path']).as_posix(),sha256=rows[0]['sha256']))
                con.read_parquet(str(other)).create_view('old_mart',replace=True)
                result[period] = compare(con,path,'select * from old_mart',FACTORS[:3])
    failures = [(m,k) for m,r in result.items() for k,v in r['values'].items()
                if v['lost'] or v['added_after_warmup'] or (v['max_difference'] or 0.)>1e-10]
    return dict(release=ref,verified_partitions=len(market['months']),months=result,
                passed=not failures,unexpected_changes=failures)
