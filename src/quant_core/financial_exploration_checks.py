"""发布前独立按来源列复算 TTM，并从原分区截短重编字段历史。"""
from collections import Counter
import math

import duckdb
import pandas as pd

from .financial_exploration_dataset import facts_query,sample_holds


def check_replay(con,reader,core,mart,release,parts,spec,audit):
    monthly=str(reader.file(mart['outputs']['monthly']))
    strict=reader.json(release['coverage'])
    difference=con.execute("""SELECT count(*) FROM read_parquet(?) a FULL JOIN
        (SELECT * FROM read_parquet(?) WHERE stage='all' AND pool='frozen') b USING(month)
        WHERE a.original_rows IS DISTINCT FROM b.original_rows OR a.strict_joint IS DISTINCT FROM b.joint_valid
        OR a.strict_profit IS DISTINCT FROM b.profit_valid OR a.strict_cash IS DISTINCT FROM b.cash_valid""",
        [monthly,str(reader.file(strict['outputs']['monthly']))]).fetchall()[0][0]
    if difference:
        raise ValueError('逐月严格版数值覆盖未能重现')
    path=str(reader.file(core['outputs']['factor_events']))
    con.read_parquet(path).create_view('factor_events')
    # 只按固定哈希选有完整算式的事件；这里只检验算术，不用于估计全市场错误率。
    events=con.execute("""WITH first_event AS (SELECT * FROM factor_events WHERE supplier_profit IS NOT NULL
        AND supplier_cash IS NOT NULL AND tiered_profit IS NOT NULL AND tiered_cash IS NOT NULL
        QUALIFY row_number() OVER(PARTITION BY security_id,report_period ORDER BY day)=1)
        SELECT * FROM first_event QUALIFY row_number() OVER(PARTITION BY right(report_period,1)
            ORDER BY sha256(concat_ws('|',?,security_id,report_period)))<=3""",
        [spec['sample']['pressure_seed']]).df().to_dict('records')
    recomputed=Counter()
    for e in events:
        q=pd.Period(e['report_period'],freq='Q')
        for channel in ('supplier','tiered'):
            for name,flow in [('profit','net_profit'),('cash','operating_cashflow')]:
                prefix=channel+'_'+name
                values={}
                for source in e[prefix+'_sources'].split('|'):
                    tier,key=source.split(':',1)
                    p,f,d=key.split('/')
                    if pd.Timestamp(d)>e['day']:
                        raise ValueError('算式出现未来组成项')
                    rows=con.execute('SELECT native_value,strict_value,strict_status FROM facts WHERE security_id=? '
                        'AND report_period=? AND field=? AND day=?',[e['security_id'],p,f,d]).fetchall()
                    if len(rows)!=1 or tier=='filing_verified' and rows[0][2]!='valid':
                        raise ValueError('组成项版本或金额证据不唯一')
                    values[pd.Period(p,freq='Q'),f]=rows[0][1 if tier=='filing_verified' else 0]
                numerator=values[q,flow]
                if q.quarter!=4:
                    numerator+=values[q-q.quarter,flow]-values[q-4,flow]
                ratio=2*numerator/(values[q,'total_assets']+values[q-4,'total_assets'])
                if not math.isclose(ratio,e[prefix],abs_tol=1e-12,rel_tol=1e-12):
                    raise ValueError('独立跨年公式与发布值不一致')
                recomputed[str(q.quarter)]+=1
    if len(recomputed)!=4:
        raise ValueError('缺少非年末实际复算')
    prefixes=[]
    for code,cut in [('002255.SZ','2022-11-01'),('600519.SH','2025-11-01')]:
        sid=con.execute('SELECT security_id FROM meta WHERE stock_code=?',[code]).fetchall()[0][0]
        with duckdb.connect(config={'threads':2}) as short:
            short.execute("""CREATE TEMP TABLE raw AS SELECT * FROM read_parquet(?) WHERE security_id=?
                AND announced_on::DATE<=?::DATE""",[parts,sid,cut])
            # 日期截短前后使用同一冻结字段映射与抽样定义，公告、异常与原始金额均按事件钟截短。
            holds=sample_holds(short,reader,audit,spec)
            holds=holds.loc[holds.security_id.eq(sid) & holds.day.le(cut)]
            policy={(r['field'],r['quarter']):r for r in core['calibration']}
            original=reader.json(release['core'])
            sql=facts_query(short,reader.file(original['field_journal']),policy,cut,holds)
            short.execute('CREATE TEMP TABLE truncated AS SELECT * FROM ('+sql+') WHERE security_id=?',[sid])
            full=str(reader.file(core['outputs']['field_events']))
            short.execute('CREATE TEMP TABLE published AS SELECT * FROM read_parquet(?) WHERE security_id=? AND day<=?',
                          [full,sid,cut])
            n,extra,missing=short.execute('''SELECT (SELECT count(*) FROM truncated),
                (SELECT count(*) FROM (SELECT * FROM truncated EXCEPT ALL SELECT * FROM published)),
                (SELECT count(*) FROM (SELECT * FROM published EXCEPT ALL SELECT * FROM truncated))''').fetchone()
            if n==0 or extra or missing:
                raise ValueError('追加未来记录改变已发布的字段前缀')
            prefixes.append(dict(code=code,cutoff=cut,identical_fields=n))
    return dict(strict_months_reproduced=70,independent_ratios_by_quarter=dict(recomputed),truncated_archives=prefixes)
