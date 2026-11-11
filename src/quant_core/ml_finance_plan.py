"""冻结 V3 原键，按公司、财报期间、缺失科目合并回查任务。"""
from pathlib import Path
import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader
from .style_coverage_sources import RELEASE as V3, bind
from .style_panel import save

NS='ml_finance_v4'
POLICY=PROJECT_ROOT/'config/ml_finance_v4.json'
PINS=PROJECT_ROOT/'config/ml_finance_release_v4.json'
FACTORS=('size','bp','ep','parent_roe_ttm','revenue_yoy','leverage','cash_profit','roa_ttm')
TTM_FACTORS=('ep','parent_roe_ttm','roa_ttm')
# 整季偏移先回到季末，避免六月30日减三个月错误得到三月30日。
def qend(expr,offset):
    return f"last_day(({expr})-({offset})*INTERVAL '3 months')::DATE"


def source_files(reader,manifest):
    return [reader.file(reader.json(ref)['outputs']['characteristics']) for ref in manifest['months'].values()]


def build_plan(settings):
    r=FrozenReader(settings)
    parent=read(V3)
    deps=dict(panel=parent['panel'],v3_sources=parent['sources'],policy=sha256(POLICY),engine=sha256(Path(__file__)))
    folder=settings.reports/NS/'plan'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':3,'memory_limit':'1800MB'}) as con:
            bind(con,'v3',source_files(r,r.json(parent['panel'])))
            con.execute("""CREATE TEMP TABLE targets AS SELECT security_id,stock_code,report_period AS main_period,kind,
                min(trade_date::DATE) lo,max(trade_date::DATE) hi,count(*) candidate_days,count_if(price_volume_valid) eligible,
                bool_or(parent_ttm_known IS NULL) want_parent,bool_or(parent_roe_ttm IS NULL) want_roe,
                bool_or(roa_ttm IS NULL) want_roa,bool_or(revenue_yoy IS NULL) want_growth,
                bool_or(leverage IS NULL) want_leverage,bool_or(cash_profit IS NULL) want_cash
                FROM v3 WHERE on_time AND security_id=stock_code GROUP BY ALL
                HAVING want_parent OR want_roe OR want_roa OR want_growth OR want_leverage OR want_cash""")
            con.execute(f"""CREATE TEMP TABLE evaluations AS WITH choices AS (SELECT t.*,n,
                {qend('main_period','n')} AS period FROM targets t CROSS JOIN range(3) a(n))
                SELECT * FROM choices WHERE (n=0 OR want_parent OR want_roa OR want_roe) AND lo<=period+250""")
            # role 的偏移去重后才读取供应商表。一份年报可同时为多个研究目标和多个交易日供数。
            rules=[('parent_profit','want_parent OR want_roe',True),('profit','want_roa OR (want_cash AND n=0)',True),
                   ('parent_equity','want_roe',False),('assets','want_roa OR (want_leverage AND n=0)',False),
                   ('revenue','want_growth AND n=0',False),('liabilities','want_leverage AND n=0',False),
                   ('ocf','want_cash AND n=0',False)]
            parts=[]
            for term,predicate,flow in rules:
                dates=['period']
                if flow:
                    dates.extend([qend('period',i) for i in range(1,5)])
                    dates.append('make_date(year(period)-1,12,31)')
                elif term in ('parent_equity','assets','revenue'):
                    dates.append(qend('period',4))
                for part in dates:
                    parts.append(f"SELECT security_id,stock_code,main_period,period,n,'{term}' term,{part} part FROM evaluations WHERE {predicate}")
            con.execute('CREATE TEMP TABLE lookups AS '+' UNION '.join(parts))
            outputs={k:out/(k+'.parquet') for k in ('targets','evaluations','lookups','requested','baseline')}
            for name in ('targets','evaluations','lookups'):
                save(con,'FROM '+name+' ORDER BY ALL',outputs[name])
            save(con,"""SELECT security_id,stock_code,part,term,count(DISTINCT main_period) target_periods
                FROM lookups GROUP BY ALL ORDER BY security_id,part,term""",outputs['requested'])
            save(con,"""SELECT p.pool,count(*) denominator,count_if(isfinite(direct_cap) AND direct_cap>0) size,
                count_if(isfinite(direct_cap) AND direct_cap>0 AND verified_book IS NOT NULL) bp,
                count_if(isfinite(direct_cap) AND direct_cap>0 AND on_time AND parent_ttm_known IS NOT NULL) ep
                FROM v3 CROSS JOIN (VALUES ('all'),('price_volume')) p(pool) WHERE pool='all' OR price_volume_valid
                GROUP BY p.pool ORDER BY p.pool""",outputs['baseline'])
            counts=con.read_parquet(str(outputs['baseline'])).filter("pool='price_volume'").fetchall()[0]
            policy=read(POLICY)
            if counts[1:]!=(policy['denominators']['price_volume'],*(policy['base_check'][k] for k in ('size','bp','ep'))):
                raise ValueError(('formula-only baseline mismatch',counts))
            return outputs,dict(targets=con.sql('SELECT count(*) FROM targets').fetchall()[0][0],
                                requested=con.read_parquet(str(outputs['requested'])).count('*').fetchall()[0][0])
    with exclusive_file_lock(settings.state/'ml-finance-v4-plan.lock'):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
