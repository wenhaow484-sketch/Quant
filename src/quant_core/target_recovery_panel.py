import duckdb
from .annual_recovery_queue import RELEASE as ANNUAL
from .annual_recovery_verify import KEY, bind_month
from .ml_complete_queue import CONNECT, bind_ref, read
from .ml_finance_panel import FEATURE_NAMES
from .published_experiments import PublicationReader
from .target_recovery_queue import RELEASE, parent_months

FIELD_GROUPS = {
    'profit': ('parent_profit_ttm_cny','consolidated_profit_ttm_cny'),
    'revenue': ('revenue_ytd_cny','prior_revenue_ytd_cny','parent_equity_end_cny',
                'parent_equity_prior_end_cny','assets_end_cny','assets_prior_end_cny'),
    'book': ('ordinary_book_cny',),
}

FIELDS = sum(FIELD_GROUPS.values(), ())


def pivot_fields(con, output, baseline_table, evidence_table, column_key, mapping):
    pivot = ','.join(f"max(new_value) FILTER(WHERE {column_key}='{key}') AS {col}" for key,col in mapping.items())
    updates = ','.join(f'coalesce(b.{col},p.{col}) AS {col}' for col in mapping.values())
    con.execute(f"""CREATE OR REPLACE TEMP TABLE {output} AS WITH p AS (
        SELECT {KEY},{pivot} FROM {evidence_table} GROUP BY {KEY})
        SELECT b.* REPLACE({updates}) FROM {baseline_table} b LEFT JOIN p USING({KEY}) ORDER BY ord""").fetchall()


def load_month(settings,month,*,view='model_features',price_volume_only=False):
    if view not in ('model_features','financial_inputs'):
        raise ValueError('Unknown financial view')
    pins = read(RELEASE)
    reader = PublicationReader(settings)
    manifest = reader.json(pins['panel'])
    refs = parent_months(reader)[month]
    item = reader.json(reader.json(manifest['outputs']['months'])[month])
    if (not pins['published'] or reader.json(pins['quality'])['dependencies']['panel'] != pins['panel']
            or manifest['dependencies']['annual'] != read(ANNUAL)['panel']
            or item['dependencies']['parent'] != refs[2] or item['dependencies']['month'] != month):
        raise ValueError('Parent month or release differs')
    with duckdb.connect(config=CONNECT) as con:
        bind_month(con,reader,*refs)
        if view == 'model_features':
            bind_ref(con,reader,'changes',item['outputs']['factor_changes'])
            pivot_fields(con,'result','annual_features','changes','factor',FEATURE_NAMES)
        else:
            bind_ref(con,reader,'changes',item['outputs']['amount_changes'])
            pivot_fields(con,'result','annual_money','changes','field',{k:k for k in FIELDS})
        where = ' WHERE price_volume_valid' if price_volume_only else ''
        return con.execute('SELECT * EXCLUDE(ord) FROM result'+where+' ORDER BY ord').fetchdf()
