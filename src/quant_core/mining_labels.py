"""Mining labels share the frozen opening-price contract, including retirement and bridge evidence."""
import json
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import numpy as np
import pandas as pd

from .experiment_samples import KEYS
from .lab_data import LabInputs
from .lab_market_formulas import catalog
from .lab_store import digest, source_pins
from .lab_windows import frozen_identity
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .market_factor_diagnostics import label_sources
from .market_factor_sources import proven_symbols
from .open_returns import build_open_labels, checked_horizons
from .infra.publication import PublicationReader


class MiningLabels:
    def __init__(self, settings, horizons):
        self.reader = PublicationReader(settings)
        self.market_ref = catalog()['market']
        self.market = self.reader.json(self.market_ref)
        self.months = self.market['months']
        self.sources = {m: part['source'] for m, part in self.months.items()}
        self.horizons = checked_horizons(horizons)
        self.pins = label_sources(self.reader, sorted(self.months), self.market['sources'])
        lab = LabInputs(settings, source_pins())
        self.identity = frozen_identity(lab)
        market_days = pd.to_datetime([d for m in sorted(self.months) for d in self.months[m]['calendar']])
        self.calendar = market_days.union(lab.calendar).sort_values()
        self.stamp = digest(dict(market=self.market_ref, horizons=self.horizons, sources={
            f: sha256(Path(__file__).with_name(f)) for f in ('mining_labels.py', 'open_returns.py', 'return_identity.py')}))
        self.folder = settings.mart / 'factor_mining_labels' / self.stamp
        self.settings = settings
        self.core = lru_cache(maxsize=4)(self._core)

    def _core(self, period):
        source = self.sources[period]
        opened = self.reader.json(source['open_selection'])
        if opened['base_core'] != source['base_core']:
            raise ValueError('开盘 Core 来源冲突 '+period)
        tables = {}
        with duckdb.connect(config={'threads': 2}) as con:
            for key in ('universe', 'status_daily', 'post_open'):
                version = opened if key == 'post_open' else source['base_core']
                path = self.reader.partition(version, key)
                tables[key] = con.read_parquet(str(path), hive_partitioning=False).df()
        q = self.reader.json(source['base_core']['quality'])
        retired = {r['stock_code']: r['known_delisting_date'] for r in q.get('known_later_delisted_coverage', [])}
        return tables, retired

    def partition(self, period):
        destination = self.folder / period
        receipt = destination / 'receipt.json'
        with exclusive_file_lock(self.folder / (period+'.lock'), timeout=600):
            if not receipt.is_file():
                result, metadata = self.calculate(period)
                with TemporaryDirectory(dir=self.folder) as temporary:
                    staging = Path(temporary) / 'part'
                    staging.mkdir()
                    stats = parquet_new(result, staging/'labels.parquet')
                    ref = dict(path=(destination/'labels.parquet').relative_to(self.settings.warehouse).as_posix(),
                               sha256=stats['sha256'])
                    json_new(staging/'receipt.json', metadata | dict(stamp=self.stamp, period=period, data=ref))
                    staging.rename(destination)
        info = json.loads(receipt.read_bytes())
        if info['stamp'] != self.stamp or info['period'] != period or info['labels'] != self.pins[period]:
            raise ValueError('标签缓存的月份或来源不符')
        self.reader.file(info['data'])
        return info

    def calculate(self, month):
        pin = self.pins[month]
        if any(pin[k] != self.sources[month][k] for k in ('base_core','open_selection')):
            raise ValueError('原标签与行情版本不符 '+month)
        with duckdb.connect(config={'threads': 2}) as con:
            original = con.read_parquet(str(self.reader.file(pin['data'])), hive_partitioning=False).df()
        original['trade_date'] = pd.to_datetime(original.trade_date)
        original = original.sort_values(['stock_code','trade_date']).reset_index(drop=True)
        first, last = original.trade_date.min(), original.trade_date.max()
        i, j = self.calendar.get_indexer([first, last])
        hs = sorted(set(self.horizons) | {5})
        days = self.calendar[i:j+max(hs)+2]
        required = [p for p in days.strftime('%Y-%m').unique() if p in self.months]
        identity = self.identity
        if month < '2021-01':
            quality = self.reader.json(self.reader.json(pin['release'])['quality'])
            identity = quality['return_identity_evidence']
        items = [self.core(p) for p in required]
        groups = {k: pd.concat([tables[k].loc[tables[k].trade_date.isin(days)] for tables,_ in items], ignore_index=True)
                  for k in ('universe','status_daily','post_open')}
        bridges = [dict(periods=[a,b], symbols=list(proven_symbols(self.reader, self.months[b]['proofs'], a,b,self.sources)))
                   for a,b in zip(required, required[1:])]
        versions = [dict(period=p, selection=self.sources[p]['open_selection']) for p in required]
        retired = {k:v for _, records in items for k,v in records.items()}
        derived, _ = build_open_labels(original, groups, days, target_period=month, source_versions=versions,
            horizons=hs, default_horizon=5, bridge_coverage=bridges, delisted=retired, identity_evidence=identity)
        derived = derived.sort_values(['stock_code','trade_date']).reset_index(drop=True)
        pd.testing.assert_frame_equal(original[KEYS], derived[KEYS], check_dtype=False)
        columns = ['label_open_post_entry_date']
        for h in hs:
            names = [f'label_open_post_{s}{h}' for s in ('','status_','valid_','exit_date_','available_at_')]
            if h in (5,10,20):
                pd.testing.assert_frame_equal(derived[names], original[names], check_dtype=False, check_exact=True,
                                              check_categorical=False)
            columns.extend(names)
        # 从独立行情发布按稳定身份和计划日期连接两端，逐条复算所有有效新期限。
        with duckdb.connect(config={'threads': 2}) as con:
            prices = con.read_parquet([str(self.reader.file(self.months[p]['data'])) for p in required],
                                      hive_partitioning=False).select('security_id','trade_date','open_post').df()
        prices = prices.set_index(['security_id','trade_date']).open_post
        for h in set(hs)-{5,10,20}:
            valid = derived.loc[derived[f'label_open_post_valid_{h}']]
            def quote(field):
                return prices.reindex(pd.MultiIndex.from_arrays([valid.security_id, valid[field]])).to_numpy()
            actual = quote(f'label_open_post_exit_date_{h}') / quote('label_open_post_entry_date') - 1
            np.testing.assert_allclose(actual, valid[f'label_open_post_{h}'], atol=1e-12, rtol=1e-12)
        return derived[KEYS+columns], dict(labels=pin, versions=versions, verified_rows=len(derived),
                                          valid={str(h):int(derived[f'label_open_post_valid_{h}'].sum()) for h in hs})
