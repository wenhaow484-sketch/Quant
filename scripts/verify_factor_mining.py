"""Compare batch values with the original single-expression interpreter on frozen months."""
import argparse

import numpy as np
import pandas as pd

import _bootstrap
from quant_core.infra.parquet import read_pinned_parquet
from quant_core.config import load_settings
from quant_core.market_formula import KEYS
from quant_core.market_formula_store import _calculate, _context
from quant_core.mining_panel import MiningPanel
from quant_core.infra.publication import PublicationReader


def check_admission(settings):
    from quant_core.factor_mining import release
    ref,rec=release(settings)
    if not rec:
        raise ValueError('尚无可核验的单因子发布')
    reader=PublicationReader(settings)
    daily=read_pinned_parquet(reader.file(rec['daily']))
    if daily.duplicated(['date','horizon','factor','stage']).any():
        raise ValueError('重复的因子日')
    protocol=rec['protocol']
    for stage in ('screen','confirm'):
        part=daily[daily.stage==stage]
        if not part.date.between(*protocol[stage]).all():
            raise ValueError('日期跨出登记区间')
    means=daily.groupby(['stage','factor','horizon'])[['ic','rank_ic']].mean()
    ranks={}
    passed={}
    for name,row in rec['factors'].items():
        s=means.loc['screen',name,:]
        scores=s.min(axis=1,skipna=False)
        primary=int(scores.idxmax()) if scores.notna().any() else int(min(s.index))
        assert primary==row['horizon']
        if scores.get(primary,-1)>protocol['threshold']:
            ranks[name]=primary
            c=means.loc[('confirm',name,primary)]
            np.testing.assert_allclose(c.to_numpy(),[row['confirm']['ic'],row['confirm']['rank_ic']],atol=1e-12)
            if c.gt(protocol['threshold']).all():
                passed[name]=scores[primary]
    assert ranks==rec['locked']
    sims=read_pinned_parquet(reader.file(rec['similarities'])).set_index(['factor','peer']).mean_abs_rank
    kept=[]
    for name in sorted(passed,key=lambda k:(-passed[k],k)):
        peers=list(protocol['prior'])+kept
        corrs=sims.loc[name].reindex(peers)
        if corrs.notna().all() and (corrs<protocol['similarity']).all():
            kept.append(name)
    assert kept==rec['admitted']
    # Independently match pairs and recompute daily Pearson and Spearman on the original rows.
    month='2022-06'
    data=read_pinned_parquet(reader.file(rec['panels'][month]))
    lab=read_pinned_parquet(reader.file(rec['labels'][month]))
    keys=['security_id','stock_code','trade_date']
    data=data.merge(lab,on=keys,validate='one_to_one')
    actual=daily[(daily.stage=='confirm') & daily.date.dt.strftime('%Y-%m').eq(month)].set_index(['date','factor','horizon'])
    checked=0
    for day,group in data.loc[data.entry_candidate].groupby('trade_date'):
        for name,h in ranks.items():
            x=group[name]
            y=group[f'label_open_post_{h}'].where(group[f'label_open_post_valid_{h}'])
            pairs=pd.concat([x.rename('x'),y.rename('y')],axis=1).dropna()
            stored=actual.loc[(day,name,h)]
            assert len(pairs)==stored.pairs
            if len(pairs)>=20:
                expected=[pairs.x.corr(pairs.y),pairs.x.rank().corr(pairs.y.rank())]
                np.testing.assert_allclose([stored.ic,stored.rank_ic],expected,atol=1e-12,equal_nan=True)
            checked+=1
    print(f"准入名单、锁定期限、去重与 {checked} 个独立相关系数对核验通过 · {ref['sha256']}",flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('months',nargs='*',default=['2014-02','2021-11','2026-10'])
    parser.add_argument('--admission-only',action='store_true')
    args=parser.parse_args()
    if args.admission_only:
        check_admission(load_settings())
        return
    panel=MiningPanel(load_settings())
    for month in args.months:
        import json
        ref=json.loads((panel.folder/month/'receipt.json').read_bytes())['data']
        batch=read_pinned_parquet(panel.reader.file(ref)).set_index(KEYS).sort_index()
        for k,formula in panel.formulas.items():
            parts,days=_context(panel.market,month,formula.lookback)
            single=_calculate(panel.reader,formula,parts,days,month).set_index(KEYS).sort_index()
            pd.testing.assert_index_equal(batch.index,single.index)
            np.testing.assert_allclose(batch[k],single.value,equal_nan=True,rtol=1e-7,atol=1e-8,
                                       err_msg=month+' '+k)
        print(f'{month} {len(panel.formulas)} 项 · 各 {len(batch)} 个证券日一致',flush=True)


if __name__=='__main__':
    main()
