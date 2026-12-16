"""Evaluate a registered batch on one shared, frozen price history per month."""
import ast
from collections import Counter
from functools import lru_cache
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from .data_api import read_pinned_parquet

from .lab_market_formulas import catalog
from .lab_store import digest
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .market_formula import FIELDS, FLAGS, INTERPRETER_SHA256, KEYS, OPS, compile_formula
from .market_formula_store import _context, formula_catalog
from .mining_hypotheses import hypotheses
from .infra.publication import PublicationReader


class BatchValues:
    """Share repeated arithmetic and windows. Invalid inputs propagate through the full window."""
    def __init__(self, frame, days, formulas):
        self.frame = frame
        self.date = pd.to_datetime(frame.trade_date)
        seq = pd.DatetimeIndex(pd.to_datetime(days)).get_indexer(self.date)
        ids = frame.security_id
        if (seq < 0).any() or ids.isna().any() or frame.duplicated(['security_id','trade_date']).any():
            raise ValueError('行情日期或稳定身份不唯一')
        new = ids.ne(ids.shift()).fillna(True).to_numpy(bool) | (np.diff(seq, prepend=-2) != 1)
        chain = frame.post_chain
        change = chain.isna() | chain.shift().isna() | chain.ne(chain.shift())
        self.segment = np.cumsum(new)
        self.post_segment = np.cumsum(new | change.fillna(True).to_numpy(bool))
        self.index = np.arange(len(frame))
        self.candidates = frame.entry_candidate.eq(True).fillna(False).to_numpy(bool)
        self.valid = (frame.identity_warning.eq(False) & frame.is_suspended.eq(False)
                      & frame.trade_status_native.eq('0')).fillna(False).to_numpy(bool)
        self.units = frame.units_verified.eq(True).fillna(False).to_numpy(bool)
        self.names = {node:ast.unparse(node) for formula in formulas for node in ast.walk(formula.tree)
                      if isinstance(node, (ast.BinOp,ast.UnaryOp,ast.Call,ast.Name))}
        self.freq = Counter(self.names.values())
        self.memo = {}

    def value(self, node, degrees):
        if isinstance(node, ast.Constant):
            return float(node.value)
        key = self.names[node]
        if key in self.memo:
            return self.memo[key]
        if isinstance(node, ast.Name):
            values = self.frame[node.id].to_numpy(dtype=float, na_value=np.nan)
            mask = self.valid & np.isfinite(values)
            if node.id in ('volume_shares','amount_cny'):
                mask &= self.units & (values >= 0)
            else:
                mask &= values > 0
            if node.id.endswith('_post'):
                mask &= self.frame.post_chain.notna().to_numpy(bool)
            result = np.where(mask, values, np.nan)
        elif isinstance(node, ast.UnaryOp):
            values = self.value(node.operand,degrees)
            result = -values if isinstance(node.op,ast.USub) else values
        elif isinstance(node, ast.BinOp):
            result = OPS[type(node.op)](self.value(node.left,degrees),self.value(node.right,degrees))
        else:
            op = node.func.id
            values = self.value(node.args[0],degrees)
            if op == 'abs':
                result = np.abs(values)
            elif op == 'log':
                result = np.log(values)
            elif op == 'rank':
                result = pd.Series(np.where(self.candidates,values,np.nan)).groupby(self.date).rank(pct=True).to_numpy()
            else:
                n = node.args[1].value
                start = self.index - (n if op == 'lag' else n-1)
                left = np.maximum(start,0)
                segments = self.post_segment if degrees[node.args[0]] else self.segment
                full = (start >= 0) & (segments[left] == segments)
                if op == 'lag':
                    invalid = np.r_[0,np.cumsum(~np.isfinite(values))]
                    full &= invalid[self.index+1] == invalid[left]
                    result = values[left]
                else:
                    rolling = pd.Series(values).rolling(n,min_periods=n)
                    result = getattr(rolling,op.removeprefix('rolling_'))().to_numpy()
                result = np.where(full,result,np.nan)
        result = np.where(np.isfinite(result),result,np.nan)
        if self.freq[key] > 1:
            self.memo[key] = result
        return result


class MiningPanel:
    def __init__(self, settings, batch=1):
        self.settings = settings
        self.reader = PublicationReader(settings)
        self.market_ref = catalog()['market']
        self.market = self.reader.json(self.market_ref)
        self.hypotheses = hypotheses()
        from .mining_extensions import extension
        for wave in range(2,batch+1):
            self.hypotheses.update(extension(wave))
        self.baseline = {'old_mom5':'mom_5','old_mom10':'mom_10','old_reversal':'mom_20',
                         'old_volatility':'realized_vol_20','old_amount_ratio':'amount_ratio_5_20'}
        self.previous = {key:job for key,job in formula_catalog(settings,self.market_ref).items()
                         if job['state']=='complete' and set(job['months'])==set(self.market['months'])}
        self.formulas = {key:compile_formula(item['expression']) for key,item in self.hypotheses.items()}
        self.stamp = digest(dict(market=self.market_ref, candidates=self.hypotheses, interpreter=INTERPRETER_SHA256,
            batch=sha256(__file__), baseline=self.baseline, previous={k:j['definition'] for k,j in self.previous.items()}))
        self.folder = settings.mart/'factor_mining_panels'/self.stamp
        self.load = lru_cache(maxsize=9)(self._load)

    def _load(self, month):
        ref = self.market['months'][month]['data']
        cols = KEYS+FLAGS+list(FIELDS)+list(self.baseline.values())+['feature_available_at','earliest_decision_at']
        return read_pinned_parquet(self.reader.file(ref), columns=cols)

    def partition(self, month):
        target = self.folder/month
        self.folder.mkdir(parents=True,exist_ok=True)
        with exclusive_file_lock(self.folder/(month+'.lock'),timeout=1200):
            if not (target/'receipt.json').is_file():
                inputs,days = _context(self.market,month,max(f.lookback for f in self.formulas.values()))
                data = pd.concat([self.load(p['period']).loc[lambda f:f.trade_date.ge(pd.Timestamp(p['calendar'][0]))]
                                  for p in inputs],ignore_index=True).sort_values(['security_id','trade_date'],ignore_index=True)
                selected = data.trade_date.ge(pd.Timestamp(month+'-01')).to_numpy()
                out = data.loc[selected,KEYS+['feature_available_at','earliest_decision_at']].reset_index(drop=True)
                feature = pd.to_datetime(out.feature_available_at,utc=True)
                decision = pd.to_datetime(out.earliest_decision_at,utc=True)
                if (not feature.dt.tz_convert('Asia/Shanghai').dt.tz_localize(None).dt.normalize().eq(out.trade_date).all()
                        or (decision.notna() & ~feature.lt(decision)).any()):
                    raise ValueError('行情与决策时间不符 '+month)
                out['entry_candidate'] = out.entry_candidate.eq(True)
                with np.errstate(all='ignore'):
                    for depth in sorted({f.lookback for f in self.formulas.values()}):
                        # Pandas rolling variance carries floating-point state. Match the
                        # original interpreter's first input day even for shorter formulas.
                        _,window = _context(self.market,month,depth)
                        block = data.loc[data.trade_date.ge(pd.Timestamp(window[0]))].reset_index(drop=True)
                        cohort = {k:f for k,f in self.formulas.items() if f.lookback==depth}
                        evaluator = BatchValues(block,window,cohort.values())
                        keep = block.trade_date.ge(pd.Timestamp(month+'-01')).to_numpy()
                        for key,f in cohort.items():
                            values = evaluator.value(f.tree,f.degrees)[keep]
                            out[key] = np.where(out.entry_candidate,values,np.nan)
                for key,field in self.baseline.items():
                    out[key] = -data.loc[selected,field].to_numpy(dtype=float,na_value=np.nan)
                for key,job in self.previous.items():
                    part = self.reader.json(job['months'][month])
                    old = read_pinned_parquet(self.reader.file(part['data']), columns=KEYS + ['value'])
                    old = old.sort_values(['security_id','trade_date'],ignore_index=True)
                    pd.testing.assert_frame_equal(out[KEYS],old[KEYS],check_dtype=False)
                    out[key] = old.value
                with TemporaryDirectory(dir=self.folder) as temp:
                    stage = Path(temp)/'part'
                    stats = parquet_new(out,stage/'values.parquet')
                    ref = dict(path=(target/'values.parquet').relative_to(self.settings.warehouse).as_posix(),
                               sha256=stats['sha256'])
                    json_new(stage/'receipt.json',dict(stamp=self.stamp,month=month,inputs=inputs,rows=len(out),data=ref))
                    stage.rename(target)
        record = json.loads((target/'receipt.json').read_bytes())
        if (record['stamp'],record['month']) != (self.stamp,month):
            raise ValueError('因子缓存版本不符')
        self.reader.file(record['data'])
        return record
