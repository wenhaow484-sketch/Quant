"""Pre-registered same-universe controls and paired daily net-return comparisons."""
import json
import pandas as pd

from .config import PROJECT_ROOT
from .csmar_indicator_study import block_mean
from .lab_training import HASH_SALT
from .lab_spec import verify


def registered_specs(window):
    path=PROJECT_ROOT/'config'/'selection_increment_v1.json'
    plan=json.loads(path.read_text(encoding='utf8'))
    if window not in ('pilot','historical') or HASH_SALT not in plan['control']:
        raise ValueError('对照窗口或哈希规则不符')
    base=json.loads((path.parent/plan['base']).read_text(encoding='utf8'))
    specs={}
    for algo in plan['algorithms']:
        name=f"{plan['study']} · {window} · {algo}"
        specs[algo]=verify(base | plan[window] | plan['contract'] | dict(algorithm=algo,name=name,model_name=name))
    return plan,specs


def paired_net_returns(navs, plan):
    daily={}
    for name,nav in navs.items():
        equity=nav.pivot(index='date',columns='phase',values='equity').sort_index()
        if equity.isna().any().any() or (equity<=0).any().any():
            raise ValueError('配对净值缺失或非正')
        daily[name]=equity/equity.shift(fill_value=nav.attrs['initial_cash'])-1
    result=[]
    for left,right in plan['primary_pairs']:
        a,b=daily[left],daily[right]
        pd.testing.assert_index_equal(a.index,b.index)
        pd.testing.assert_index_equal(a.columns,b.columns)
        delta=(a-b).mean(axis=1)
        result.append(dict(left=left,right=right,days=len(delta),phases=len(a.columns),
            mean_daily_net_difference=float(delta.mean()),
            quarters={str(k):float(v) for k,v in delta.groupby(delta.index.to_period('Q')).mean().items()},
            intervals={str(w):block_mean(delta,w,plan['repeats'],plan['seed']) for w in plan['block_lengths']}))
    return result


def verify_prefix(short, full, read):
    if short['contract']!=full['contract'] or short['start']!=full['start'] or short['end']>=full['end']:
        raise ValueError('前缀核验要求相同起点、契约及不同终点')
    counts={}
    for key,sort in [('nav',['phase','date']),('orders',['phase','date']),('holdings',['phase','date','security_id'])]:
        small=read(short['outputs'][key])
        large=read(full['outputs'][key])
        prefix=large.loc[large.date.le(pd.Timestamp(short['end']))]
        def ordered(frame):
            return frame.sort_values(sort,kind='stable').reset_index(drop=True)
        pd.testing.assert_frame_equal(ordered(small),ordered(prefix),check_exact=True,check_dtype=False)
        counts[key]=len(small)
    return counts


def verify_release(settings):
    """Verify the published sources, identical prediction keys and primary paired returns offline."""
    import duckdb
    from .config import within_root
    from .infra.hashing import sha256
    from .infra.publication import PublicationReader
    reader=PublicationReader(settings)
    pins=json.loads((PROJECT_ROOT/'config/selection_release_v1.json').read_text(encoding='utf8'))
    counts={}
    with duckdb.connect(config={'threads':2,'memory_limit':'512MB'}) as con:
        for window in ('pilot','historical'):
            report=reader.json(pins[window])
            plan,specs=registered_specs(window)
            if report['plan']!=plan or report['study']!=pins['study']:
                raise ValueError('发布与登记方案不同')
            models={};navs={}
            for name,ref in report['sources'].items():
                publication=reader.json(ref)
                if verify(publication['spec'])!=specs[name]:
                    raise ValueError('原始运行与对照方案不同')
                item=publication['results'][0]
                models[name]=item['prediction']['parts']
                for version in item['prediction']['versions']:
                    reader.file(version['model'])
                implementation=publication['implementation']
                bundle=within_root(reader.file(ref).parent,implementation['snapshot'])
                for relative,digest in implementation['files_sha256'].items():
                    if sha256(within_root(bundle,relative))!=digest:
                        raise ValueError('历史运行的源码副本与登记摘要不符')
                account=item['account']
                for output in account['outputs'].values():
                    reader.file(output)
                navs[name]=con.read_parquet(str(reader.file(account['outputs']['nav']))).df()
                navs[name].attrs['initial_cash']=account['contract']['initial_cash']
            if set(models)!=set(plan['algorithms']) or paired_net_returns(navs,plan)!=report['paired']:
                raise ValueError('配对统计与登记报告不符')
            months=set(models['IdentityHash'])
            if not all(set(parts)==months for parts in models.values()):
                raise ValueError('同池预测月份不匹配')
            rows=0
            for month in sorted(months):
                keys='SELECT trade_date,security_id,stock_code FROM read_parquet(?)'
                def inputs(algo):
                    return [str(reader.file(ref)) for ref in models[algo][month]]
                base=inputs('IdentityHash')
                count,distinct=con.execute('SELECT count(*),count(DISTINCT (trade_date,security_id)) FROM ('+keys+')',
                                           [base]).fetchone()
                if count!=distinct:
                    raise ValueError('同池基准存在重复身份日')
                rows+=count
                for name in ('Ridge','XGBoost'):
                    other=inputs(name)
                    sql=f'WITH a AS ({keys}), b AS ({keys}) SELECT * FROM ((FROM a EXCEPT ALL FROM b) UNION ALL (FROM b EXCEPT ALL FROM a)) LIMIT 1'
                    if con.execute(sql,[base,other]).fetchone() is not None:
                        raise ValueError('不同方法预测的完整证券日键不一致')
            counts[window]=dict(prediction_keys=rows,months=len(months),paired_days=len(navs['XGBoost'].date.unique()))
        for name in ('exposure','quote_diagnostics','bp_coverage','deployment'):
            reader.json(pins[name])
        for ref in pins['early_months']:
            review=reader.json(ref)
            if not review['open_pass'] or review['verified_open']!=review['rows']:
                raise ValueError('早期窗口的开盘验证不完整')
    return counts
