"""Observe every admitted single factor after admission without changing its status or horizon."""
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

import _bootstrap
from quant_core.config import load_settings
from quant_core.factor_mining import months, release
from quant_core.lake import json_new, parquet_new
from quant_core.locking import exclusive_file_lock
from quant_core.market_formula_store import _replace
from quant_core.market_month import file_reference
from quant_core.mining_stats import aggregate, clean_table, daily_stats, stability
from quant_core.published_experiments import PublicationReader


def observe(settings):
    pin,rec=release(settings)
    if not rec:
        raise ValueError('尚无锁定的单因子发布')
    base=settings.reports/'factor_mining_v1'/rec['study']
    target=base/'post_admission'
    reader=PublicationReader(settings)
    with exclusive_file_lock(base/'post_admission.lock',timeout=600):
        if not (target/'report.json').exists():
            by_h={}
            for name in rec['admitted']:
                h=rec['factors'][name]['horizon']
                by_h.setdefault(h,[]).append(name)
            periods={'validation':['2024-01-01','2024-12-31'],'historical':['2025-01-01','2026-10-30']}
            parts=[]
            summary={}
            for stage,span in periods.items():
                slices=[]
                for month in months(rec['panels'],span):
                    keys=['security_id','stock_code','trade_date','entry_candidate']
                    x=pd.read_parquet(reader.file(rec['panels'][month]),columns=keys+rec['admitted'])
                    y=pd.read_parquet(reader.file(rec['labels'][month]))
                    slices.append(daily_stats(x,y,by_h,span[1]))
                section=pd.concat(slices,ignore_index=True)
                parts.append(section.assign(stage=stage))
                summary[stage]={row['factor']:row|{'stability':stability(section[section.factor==row['factor']])}
                                for row in clean_table(aggregate(section))}
            with TemporaryDirectory(dir=base) as tmp:
                staged=Path(tmp)/'result'
                stat=parquet_new(pd.concat(parts,ignore_index=True),staged/'daily.parquet')
                daily=dict(path=(target/'daily.parquet').relative_to(settings.warehouse).as_posix(),sha256=stat['sha256'])
                json_new(staged/'report.json',dict(source=pin,periods=periods,summary=summary,daily=daily))
                staged.rename(target)
        report=file_reference(settings,target/'report.json')
        output=reader.json(report)
        if output['source']!=pin:
            raise ValueError('后续单因子观察与准入发布不符')
        reader.file(output['daily'])
        _replace(base/'post_admission_ref.json',report)
        print('后续单因子观察已发布 '+report['sha256'],flush=True)
        return output


if __name__=='__main__':
    observe(load_settings())
