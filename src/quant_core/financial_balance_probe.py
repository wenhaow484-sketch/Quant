"""Bounded, reproducible capability observations. No production supplier or admission changes."""
from dataclasses import replace
import inspect

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .financial_filing_subjects import read
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .reference_data import ReferenceProvider, collect
from .reference_quality import read_raw
from .replay_inputs import FrozenReader

POLICY = PROJECT_ROOT / 'config/financial_balance_source_v1.json'


def tasks(policy):
    rows = [dict(id=f'{code}-{q}-{day}-{int(latest)}', method='get_fina_reports',
                 params=dict(symbol=code, start_quarter=q, end_quarter=q, date=day,
                             fields=[], is_latest=latest))
            for code, q, day, latest in policy['full_report_probes']]
    return rows + [dict(id='bulletin-not-formal', **policy['complementary_probe'])]


def probe(settings):
    import panda_data
    from importlib.metadata import version
    plan = tasks(read(POLICY))
    deps = dict(policy=sha256(POLICY), plan=fingerprint(plan), implementation=sha256(__file__))
    # Keep Raw temporary paths under the Windows legacy path length; full hashes stay in receipt.
    root = settings.reports / 'balance_probe_v1' / fingerprint(deps)[:16]
    isolated = replace(settings, warehouse=root, catalog=root/'catalog.duckdb',
                       **{k:root/k for k in ('raw', 'state', 'reports', 'core', 'mart')})
    dest = root/'receipt.json'
    with exclusive_file_lock(root/'collect.lock'):
        reader = FrozenReader(isolated)
        if dest.exists():
            receipt = read(dest)
            if receipt['dependencies'] != deps:
                raise ValueError('probe namespace collision')
            collection = reader.json(receipt['collection'])
            for item in collection['results']:
                read_raw(reader, item['record'])
            return dest
        path = collect(isolated, plan, provider=ReferenceProvider(settings, plan), max_attempts=1)
        report = read(path)
        if any(it['status'] not in ('OK','EMPTY') for it in report['results']):
            raise RuntimeError('incomplete probe; see isolated collection, no quality decision')
        obs = []
        for it in report['results']:
            frame, meta = read_raw(reader, it['record'])
            if meta['params'] != it['task']['params'] or meta['method'] != it['task']['method']:
                raise ValueError('mismatched Raw receipt')
            obs.append(dict(task=it['task'], rows=len(frame), columns=list(frame.columns),
                            fetched_at=meta['fetched_at'], raw_sha256=it['record']['manifest_sha256'],
                            null_cells=int(frame.isna().sum().sum())))
        names=['get_fina_reports','get_fina_performance','get_stock_disclosure_date','get_audit_opinion',
               'get_fina_forecast','get_factor','get_fina_statement','get_fina_ex']
        json_new(dest, dict(dependencies=deps, collection=file_reference(isolated,path), observations=obs,
                            sdk_version=version('panda_data'),sdk={n:str(inspect.signature(getattr(panda_data,n)))
                            for n in names if hasattr(panda_data,n)}))
    return dest
