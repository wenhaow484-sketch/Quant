from .config import PROJECT_ROOT
from .ml_complete_queue import RELEASE as V9, bind_ref, read
from .ml_finance_panel import FEATURE_NAMES

POLICY = PROJECT_ROOT / 'config/profit_pilot_v1.json'

RELEASE = PROJECT_ROOT / 'config/profit_pilot_release_v1.json'

FACTORS = ('ep', 'parent_roe_ttm', 'roa_ttm')


def baseline(reader):
    policy, pins = read(POLICY), read(V9)
    if (pins.get('published') is not True or pins['panel']['sha256'] != policy['v9_panel_sha256']
            or pins['evidence']['sha256'] != policy['v9_evidence_sha256']):
        raise ValueError('Profit pilot requires its original, published V9 baseline')
    months = reader.json(pins['panel'])['months']
    if len(months) != policy['months']:
        raise ValueError('Unexpected V9 monthly scope')
    return pins, months


def numbered(con, reader, name, ref):
    con.read_parquet(str(reader.file(ref)), file_row_number=True).project(
        '* EXCLUDE(file_row_number),file_row_number AS ord').create_view(name, replace=True)


def merged_month(con, reader, original, supplement):
    """Bind the unchanged V9 columns and fill exclusively accepted formerly-null cells in original order."""
    numbered(con, reader, 'base_features', reader.json(original)['outputs']['model_features'])
    bind_ref(con, reader, 'pilot_changes', reader.json(supplement)['outputs']['profit_factor_changes'])
    bad, duplicate = con.execute("""SELECT count(*) FILTER(WHERE old_value IS NOT NULL OR NOT isfinite(new_value)
        OR new_value IS NULL OR factor NOT IN ('ep','parent_roe_ttm','roa_ttm')),
        count(*)-count(DISTINCT(ord,factor)) FROM pilot_changes""").fetchall()[0]
    if bad or duplicate:
        raise ValueError('Invalid or repeated pilot feature patch')
    checks = ' OR '.join(f"(p.factor='{k}' AND b.{FEATURE_NAMES[k]} IS NOT NULL)" for k in FACTORS)
    if con.execute(f"""SELECT count(*) FROM pilot_changes p LEFT JOIN base_features b USING(ord,security_id,stock_code,trade_date)
        WHERE b.ord IS NULL OR {checks}""").fetchall()[0][0]:
        raise ValueError('Pilot patch changes a V9 value or has a mismatched candidate key')
    pivot = ','.join(f"max(new_value) FILTER(WHERE factor='{k}') AS {k}" for k in FACTORS)
    fill = ','.join(f'coalesce(b.{FEATURE_NAMES[k]},p.{k}) AS {FEATURE_NAMES[k]}' for k in FACTORS)
    con.execute(f"""CREATE OR REPLACE TEMP VIEW pilot_features AS WITH p AS
        (SELECT ord,{pivot} FROM pilot_changes GROUP BY ord)
        SELECT b.* REPLACE({fill}) FROM base_features b LEFT JOIN p USING(ord)""")
