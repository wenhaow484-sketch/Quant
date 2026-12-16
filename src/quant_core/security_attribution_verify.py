"""Read-only verification of the published attribution against both original NAV ledgers."""
import json

import duckdb
import numpy as np
import pandas as pd

from .config import PROJECT_ROOT, within_root
from .infra.hashing import sha256
from .infra.publication import PublicationReader
from .security_attribution import ARMS, DAY, PARTS


def verify(settings):
    reader=PublicationReader(settings)
    ref=json.loads((PROJECT_ROOT/'config/security_attribution_release_v1.json').read_bytes())
    report=reader.json(ref)
    historical_pin=json.loads((PROJECT_ROOT/'config/selection_release_v1.json').read_bytes())['historical']
    hist=reader.json(historical_pin)
    if report['historical']!=historical_pin or report['sources']!=hist['sources']:
        raise ValueError('stock_attribution_source_mismatch')
    producer=reader.json(report['implementation'])
    bundle=within_root(reader.file(report['implementation']).parent,producer['snapshot'])
    if any(sha256(within_root(bundle,k))!=v for k,v in producer['files_sha256'].items()):
        raise ValueError('stock_attribution_producer_mismatch')
    reader.file(producer['cli'])
    for part in report['quote_sources'].values():
        reader.file(part)
    daily=[]
    details_count=0
    with duckdb.connect() as con:
        def load(ref):
            return con.read_parquet(str(reader.file(ref))).df()
        for q,output in report['quarters'].items():
            d=load(output['daily']).set_index(DAY).sort_index()
            stocks=load(output['stocks'])
            detail=load(output['details'])
            reader.file(output['blocked'])
            if not d.index.is_unique or not (d.index.get_level_values('date').to_period('Q').astype(str)==q).all():
                raise ValueError('invalid_release_quarter')
            totals=detail.groupby(DAY)[PARTS].sum().reindex(d.index,fill_value=0)
            np.testing.assert_allclose(totals,d[PARTS],atol=1e-12,rtol=0)
            by_stock=detail.groupby('security_id')[PARTS].sum().mul(10000/len(d)).sort_index()
            original=stocks.set_index('security_id').sort_index()
            if not original.index.equals(by_stock.index):
                raise ValueError('security_summary_keys_mismatch')
            np.testing.assert_allclose(by_stock,original[PARTS],atol=1e-10,rtol=0)
            daily.append(d)
            details_count+=len(detail)
        published=pd.concat(daily).sort_index()
        returns=[]
        for name in ARMS:
            account=reader.json(hist['sources'][name])['results'][0]['account']
            if report['order_refs'][name]!=account['outputs']['orders']:
                raise ValueError('original_order_reference_mismatch')
            reader.file(account['outputs']['orders'])
            nav=load(account['outputs']['nav']).set_index(DAY).sort_index()
            if not nav.index.equals(published.index):
                raise ValueError('account_phase_calendar_mismatch')
            returns.append(nav.equity/nav.groupby(level='phase').equity.shift(fill_value=account['contract']['initial_cash'])-1)
        np.testing.assert_allclose(published.net,returns[0]-returns[1],atol=1e-12,rtol=0)
    return dict(quarters=len(daily),dates=published.index.unique('date').size,phase_days=len(published),
                stock_phase_days=details_count,errors_cny=report['errors_cny'])
