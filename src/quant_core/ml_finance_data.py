"""按不可变发布读取一个月的 ML 特征，默认保留原候选和当前报告期缺值。"""
import duckdb

from .config import PROJECT_ROOT,load_settings
from .csmar_financial import read
from .ml_finance_panel import FEATURE_NAMES
from .ml_finance_plan import PINS
from .replay_inputs import FrozenReader
from .style_panel import KEY,ORDER


def _month_reference(month,version,settings):
    settings=load_settings() if settings is None else settings
    reader=FrozenReader(settings)
    releases={'v4':PINS,'v5':PROJECT_ROOT/'config/ml_profit_release_v5.json','v6':PROJECT_ROOT/'config/ml_parent_release_v6.json',
              'v7':PROJECT_ROOT/'config/ml_coverage_release_v7.json',
              'v8':PROJECT_ROOT/'config/ml_disclosure_release_v8.json',
              'v9':PROJECT_ROOT/'config/ml_complete_release_v9.json'}
    if version not in releases:
        raise ValueError('unknown ML financial release')
    release=read(releases[version])
    if 'panel' not in release or (version=='v9' and release.get('published') is not True):
        raise ValueError('该财务版本尚未发布完整面板')
    panel=reader.json(release['panel'])
    if month not in panel['months']:
        raise ValueError('month outside the frozen ML release')
    manifest=reader.json(panel['months'][month])
    return reader,release,manifest


def _check_population(frame,manifest,price_volume_only):
    expected=manifest['statistics']['price_volume' if price_volume_only else 'rows']
    if len(frame)!=expected or frame.duplicated(['security_id','trade_date']).any():
        raise ValueError('monthly candidate keys differ')


def load_month(month,*,settings=None,price_volume_only=False,include_fallback=False,version='v4'):
    """读取冻结财务发布（注意：因历史兼容默认仍为旧版 v4；新研究请统一改用 quant_core.data_api.read_financial(..., version='latest')）。"""
    reader,release,manifest=_month_reference(month,version,settings)
    refs=manifest['outputs']
    with duckdb.connect(config={'threads':2,'memory_limit':'1000MB'}) as con:
        con.read_parquet(str(reader.file(refs['model_features']))).create_view('features')
        columns='f.*'
        source='features f'
        if include_fallback:
            con.read_parquet(str(reader.file(refs['ttm_fallbacks']))).create_view('fallbacks')
            columns+=',b.* EXCLUDE(security_id,stock_code,trade_date)'
            source+=f' JOIN fallbacks b USING({KEY})'
        where=' WHERE f.price_volume_valid' if price_volume_only else ''
        frame=con.sql(f'SELECT {columns} FROM {source}{where} ORDER BY {ORDER}').df()
    _check_population(frame,manifest,price_volume_only)
    frame.attrs.update(release=release['version'],month=month,features=list(FEATURE_NAMES.values()),
                       source_sha256=refs['model_features']['sha256'],
                       fallback_sha256=refs['ttm_fallbacks']['sha256'] if include_fallback else None)
    return frame


def _load_amounts(month,version,output,settings,price_volume_only):
    reader,release,manifest=_month_reference(month,version,settings)
    ref=manifest['outputs'][output]
    with duckdb.connect(config={'threads':2,'memory_limit':'1000MB'}) as con:
        con.read_parquet(str(reader.file(ref))).create_view('amounts')
        where=' WHERE price_volume_valid' if price_volume_only else ''
        frame=con.sql('FROM amounts'+where+' ORDER BY '+ORDER).df()
    _check_population(frame,manifest,price_volume_only)
    frame.attrs.update(release=release['version'],month=month,unit='CNY',source_sha256=ref['sha256'])
    return frame


def load_parent_profit_month(month,*,settings=None,price_volume_only=False,version='v6'):
    """共用的当期归母利润 TTM，按月及冻结版本查询。既有调用继续使用 V6。"""
    if version not in ('v6','v7','v8','v9'):
        raise ValueError('shared parent earnings require v6 through v9')
    return _load_amounts(month,version,'parent_amounts',settings,price_volume_only)


def load_financial_inputs_month(month,*,settings=None,price_volume_only=False,version='v7'):
    """当前报告期的共享金额与时钟。默认保持 V7；V8 使用其独立发布引用。"""
    if version not in ('v7','v8','v9'):
        raise ValueError('shared financial inputs require v7 through v9')
    return _load_amounts(month,version,'financial_inputs',settings,price_volume_only)
