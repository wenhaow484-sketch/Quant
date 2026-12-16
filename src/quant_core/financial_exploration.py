"""供应商历史探索的冻结输入、独立抽样框及分组。分组资料只用于描述和抽样。"""
from collections import Counter
from datetime import timedelta
import hashlib
import json
from pathlib import Path

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT
from .financial_collection import HistoricalScope
from .financial_filing_subjects import read
from .financial_warehouse import read_core
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .reference_data import collect
from .reference_quality import read_raw
from .replay_inputs import FrozenReader

PLAN = PROJECT_ROOT / 'config/financial_exploration_v1.json'
FIELDS = ('net_profit','operating_cashflow','total_assets')
PAIR = ('net_profit_to_assets_ttm','operating_cash_to_assets_ttm')


def inputs(settings):
    spec = read(PLAN)
    release = read(PROJECT_ROOT / spec['strict_release'])
    reader = FrozenReader(settings)
    core, parts, checks, ids = read_core(settings,reader.file(release['core']))
    return spec, release, reader, core, parts, checks, ids


def collect_metadata(settings):
    codes = HistoricalScope(settings).codes
    jobs = [dict(id=f'financial_exploration_metadata_{i//100:03d}', method='get_stock_detail',
                 params=dict(symbol=codes[i:i+100],date=read(PLAN)['cutoff'],
                             fields=['symbol','name','listed_date','de_listed_date','sector_code_name','board_type']))
            for i in range(0,len(codes),100)]
    return collect(settings,jobs)


def rank(seed,*values):
    return hashlib.sha256('|'.join(map(str,(seed,*values))).encode()).hexdigest()


def draw(frame, period, arm, seed, quota):
    """层内按固定哈希进行不放回抽样。空层余量给总体最大的尚未抽尽层。"""
    sizes = frame.stratum.value_counts().to_dict()
    counts = {k:1 for k in sizes}
    if len(sizes)>quota:
        raise ValueError('配额小于非空层数')
    while sum(counts.values()) < min(quota,len(frame)):
        k = max((k for k in sizes if counts[k]<sizes[k]),key=lambda k:(sizes[k]/counts[k],k))
        counts[k] += 1
    chosen = []
    for k,sub in frame.groupby('stratum',sort=True):
        keys = sorted(sub.to_dict('records'),key=lambda r:rank(seed,arm,period,r['security_id']))
        for row in keys[:counts[k]]:
            chosen.append(row | dict(arm=arm,period=period,stratum=k,frame_n=sizes[k],draw_n=counts[k],
                probability=counts[k]/sizes[k],weight=sizes[k]/counts[k]))
    return chosen


def freeze_frame(settings,metadata):
    spec,release,reader,core,parts,_,ids = inputs(settings)
    scope = HistoricalScope(settings)
    meta_ref = file_reference(settings,metadata)
    deps = dict(protocol=sha256(PLAN),strict=release['core'],metadata=meta_ref,scope=scope.inputs['acceptance'],
                model_plan=sha256(PROJECT_ROOT/spec['model_baseline']),implementation=sha256(__file__))
    root = settings.reports/'financial_exploration_frames_v1'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True)
    dest = root/'frame.json'
    with exclusive_file_lock(root/'build.lock'):
        if dest.exists():
            for ref in read(dest)['outputs'].values():
                reader.file(ref)
            return dest
        result = reader.json(meta_ref)
        labels = []
        for item in result['results']:
            task = item['task']
            if task['method']!='get_stock_detail' or task['params']['date']!=spec['cutoff']:
                raise ValueError('辅助资料批次不符')
            if item['status']=='OK':
                data,_ = read_raw(reader,item['record'])
                if not data.symbol.isin(task['params']['symbol']).all():
                    raise ValueError('辅助资料包含非目标证券')
                labels.append(data)
        cols = ['symbol','listed_date','de_listed_date','sector_code_name','board_type']
        meta = pd.concat(labels,ignore_index=True)[cols] if labels else pd.DataFrame(columns=cols)
        if meta.symbol.duplicated().any():
            raise ValueError('辅助分组代码不唯一')
        with duckdb.connect() as con:
            risk = con.execute('SELECT security_id,bool_or(is_st) AS ever_st FROM read_parquet(?) GROUP BY ALL',
                               [[str(p) for p in scope.months.values()]]).df()
            days = con.execute('SELECT security_id,report_period,announced_on,min(stock_code) AS symbol,'
                'max(total_assets) AS assets FROM read_parquet(?) GROUP BY ALL ORDER BY 1,2,3',[parts]).df()
        info = scope.identities.merge(meta,left_on='stock_code',right_on='symbol',how='left').merge(risk,on='security_id')
        info['industry'] = info.sector_code_name.fillna('unknown').replace('','unknown')
        info['listing_year'] = pd.to_numeric(info.listed_date.astype(str).str.extract(r'((?:19|20)\d\d)')[0],
                                             errors='coerce').astype('Int64')
        info['board'] = info.stock_code.map(lambda s:'科创板' if s.startswith('688') else
            '创业板' if s.startswith(('300','301')) else '沪市主板' if s.endswith('SH') else '深市主板')
        info['delisted_aux'] = info.de_listed_date.astype(str).str.match(r'(?:19|20)\d\d[-/]?\d\d')
        info['stratum'] = 'other'
        tech = info.industry.str.contains('计算机|电子|软件|信息技术|通信') | info.board.isin(['科创板','创业板'])
        info.loc[tech,'stratum']='technology_or_growth_board'
        info.loc[info.ever_st.eq(True)|info.delisted_aux,'stratum']='risk_or_delisted'
        info.loc[info.industry.str.contains('银行|保险|证券|金融|资本市场'),'stratum']='financial'
        info = info.sort_values(['security_id','first_observed','stock_code'])
        issuers = info.drop_duplicates('security_id').set_index('security_id',drop=False)
        cols = ['security_id','stock_code','industry','board','stratum','listing_year','delisted_aux']
        universe = issuers[cols].reset_index(drop=True)
        seed=spec['sample']['seed']
        packages=[]
        by_key={k:g for k,g in days.groupby('report_period')}
        for q in pd.period_range(spec['first_period'],spec['last_period'],freq='Q'):
            period=str(q).lower()
            quarters=by_key[period]
            forward=universe.loc[universe.security_id.isin(quarters.security_id)]
            quota = spec['sample']['units_per_direction_period']
            for selected in draw(forward,period,'forward',seed,quota):
                rows=quarters.loc[quarters.security_id.eq(selected['security_id'])].sort_values('announced_on')
                ix=0
                if len(rows)>1 and int(rank(seed,period,selected['security_id'],'role'),16)%2:
                    ix=1+int(rank(seed,period,selected['security_id'],'date'),16)%(len(rows)-1)
                row=rows.iloc[ix]
                day=row.announced_on.date()
                packages.append(selected | dict(stock_code=row.symbol,day=str(day),role='first' if ix==0 else 'later',
                    conditional_day_probability=1 if len(rows)==1 else .5 if ix==0 else .5/(len(rows)-1),
                    window_start=str(day-timedelta(days=32)),window_end=min(spec['cutoff'],str(day+timedelta(days=32))),
                    size_assets=row.assets))
            for selected in draw(universe,period,'reverse',seed,quota):
                packages.append(selected | dict(day=None,role='directory_window',conditional_day_probability=1,
                    window_start=str((q+1).start_time.date()),window_end=min(spec['cutoff'],str((q+1).end_time.date())),
                    size_assets=None))
        # 变更代码的身份在目录方向查该身份的全部代码。
        aliases=info.groupby('security_id').stock_code.agg(list).to_dict()
        for p in packages:
            p['codes'] = aliases[p['security_id']] if p['arm']=='reverse' else [p['stock_code']]
            p['package_id']=rank(seed,p['arm'],p['period'],p['security_id'])[:24]
        sample=pd.DataFrame(packages)
        paths={}
        for name,data in [('sample',sample),('issuer_metadata',info)]:
            path=root/(name+'.parquet')
            if not path.exists():
                parquet_new(data,path)
            paths[name]=file_reference(settings,path)
        json_new(dest,dict(kind='financial_exploration_frame_v1',dependencies=deps,outputs=paths,
                           arms=dict(Counter(sample.arm)),metadata_rows=len(meta),
                           strata=universe.stratum.value_counts().to_dict()))
    return dest
