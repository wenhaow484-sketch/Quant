"""Restartable single-factor admission and versioned storage of all outcomes."""
import json
import os
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from .lab_store import digest, now
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .market_formula_store import _replace
from .infra.artifacts import file_reference
from .mining_labels import MiningLabels
from .mining_panel import MiningPanel
from .mining_stats import aggregate, choose, clean_table, daily_stats, paired_stats, stability
from .infra.publication import PublicationReader


def _read_parquet(path, columns=None):
    """通过 DuckDB 读取 Parquet，避免在 pandadata（NumPy 1.26）环境中触发 PyArrow 导入冲突。"""
    projection = '*' if columns is None else ','.join('"' + str(c).replace('"', '""') + '"' for c in columns)
    with duckdb.connect() as db:
        return db.execute(f'SELECT {projection} FROM read_parquet(?, hive_partitioning=false)', [str(path)]).df()

SCREEN = ('2013-01-01','2020-12-31')
CONFIRM = ('2021-01-01','2023-12-31')
TARGET = 10
THRESHOLD = .03
SIMILARITY = .90


def state_dir(settings):
    return settings.state/'factor_mining_v1'


def read_status(settings):
    path = state_dir(settings)/'progress.json'
    return json.loads(path.read_bytes()) if path.is_file() else {}


def release(settings,reference=None):
    pointer = state_dir(settings)/'latest.json'
    if reference is None and not pointer.is_file():
        return None,{}
    ref = reference or json.loads(pointer.read_bytes())
    reader = PublicationReader(settings)
    rec = reader.json(ref)
    if rec['kind']!='single_factor_mining_v1' or rec['protocol']['threshold']!=THRESHOLD:
        raise ValueError('单因子准入发布不匹配')
    return ref,rec


def months(selected,span):
    return sorted(m for m in selected if span[0][:7]<=m<=span[1][:7])


def frozen_json(path,record):
    if path.is_file():
        if json.loads(path.read_bytes())!=record:
            raise ValueError('已锁定的登记内容不同 '+path.name)
    else:
        _replace(path,record)


class Study:
    def __init__(self,settings,horizons,batch=1):
        self.settings = settings
        self.labels = MiningLabels(settings,horizons)
        self.panel = MiningPanel(settings,batch)
        self.reader = PublicationReader(settings)
        self.protocol = dict(screen=list(SCREEN),confirm=list(CONFIRM),horizons=sorted(self.labels.horizons),
            threshold=THRESHOLD,similarity=SIMILARITY,target=TARGET,min_pairs=20,
            choose='max min(daily mean IC, daily mean RankIC); tie shortest horizon',
            candidates=self.panel.hypotheses,batch=batch,market=self.panel.market_ref,panel=self.panel.stamp,labels=self.labels.stamp,
            stats=sha256(Path(__file__).with_name('mining_stats.py')),implementation=sha256(__file__),
            prior={k:j['name'] for k,j in self.panel.previous.items()}|self.panel.baseline)
        self.id = digest(self.protocol)
        self.folder = settings.reports/'factor_mining_v1'/self.id
        self.folder.mkdir(parents=True,exist_ok=True)
        frozen_json(self.folder/'protocol.json',self.protocol)
        self.progress = {}

    def update(self,**fields):
        self.progress.update(fields)
        _replace(state_dir(self.settings)/'progress.json',self.progress | dict(id=self.id,time=now(),pid=os.getpid()))
        print(fields,flush=True)

    def daily(self,stage,span,by_h):
        collected = []
        for month in months(self.panel.market['months'],span):
            file = self.folder/stage/(month+'.parquet')
            receipt = file.with_suffix('.json')
            if receipt.is_file():
                path = self.reader.file(json.loads(receipt.read_bytes()))
                daily = _read_parquet(path)
            else:
                p = self.panel.partition(month)
                l = self.labels.partition(month)
                names = sorted({k for group in by_h.values() for k in group})
                cols = ['security_id','stock_code','trade_date','entry_candidate']
                features = _read_parquet(self.reader.file(p['data']), cols + names)
                labels = _read_parquet(self.reader.file(l['data']))
                daily = daily_stats(features,labels,by_h,span[1])
                self.save_table(file,daily)
            collected.append(daily)
            self.update(stage=stage,month=month)
        return pd.concat(collected,ignore_index=True)

    def save_table(self,path,frame):
        # An interruption between writing the data and its receipt is recoverable.
        from uuid import uuid4
        temp = path.with_name(path.name+'.'+uuid4().hex+'.partial')
        try:
            parquet_new(frame,temp)
            os.replace(temp,path)
        finally:
            temp.unlink(missing_ok=True)
        ref = file_reference(self.settings,path)
        _replace(path.with_suffix('.json'),ref)
        return ref

    def similarities(self,ordered):
        existing = list(self.protocol['prior'])
        parts = []
        for month in months(self.panel.market['months'],SCREEN):
            path = self.folder/'similarities'/(month+'.parquet')
            receipt = path.with_suffix('.json')
            if not receipt.is_file():
                ref = self.panel.partition(month)['data']
                columns = ['trade_date','entry_candidate',*existing,*ordered]
                frame = _read_parquet(self.reader.file(ref), columns)
                rows = []
                for _,day in frame.loc[frame.entry_candidate].groupby('trade_date'):
                    for i,name in enumerate(ordered):
                        peers = existing + ordered[:i]
                        if not peers:
                            continue
                        result,_ = paired_stats(day[peers].to_numpy(dtype=float),day[name].to_numpy(dtype=float),True)
                        rows.extend((name,peer,abs(v)) for peer,v in zip(peers,result[:,1]) if np.isfinite(v))
                table = pd.DataFrame(rows,columns=['factor','peer','abs_rank']).groupby(['factor','peer'],as_index=False).agg(
                    value=('abs_rank','sum'),days=('abs_rank','size'))
                self.save_table(path,table)
            parts.append(_read_parquet(self.reader.file(json.loads(receipt.read_bytes()))))
            self.update(stage='deduplicate',month=month)
        table = pd.concat(parts,ignore_index=True).groupby(['factor','peer']).sum()
        return table.value.div(table.days).to_dict()

    def run(self):
        names = list(self.panel.hypotheses)
        self.update(state='running',stage='screen',accepted=0,total=len(names),target=TARGET)
        screen = self.daily('screen',SCREEN,{h:names for h in self.labels.horizons})
        screen_summary = aggregate(screen)
        locks = choose(screen_summary)
        locked = {key:int(row.horizon) for key,row in locks.iterrows() if row.weak>THRESHOLD}
        frozen_json(self.folder/'locked.json',locked)
        groups = {h:[key for key in locked if locked[key]==h] for h in sorted(set(locked.values()))}
        confirm = self.daily('confirm',CONFIRM,groups) if groups else screen.iloc[:0].copy()
        tests = aggregate(confirm).set_index('factor')
        ordered = [name for name in locks.sort_values(['weak','factor'],ascending=[False,True]).index
                   if name in tests.index and min(tests.loc[name,'ic'],tests.loc[name,'rank_ic'])>THRESHOLD]
        sims = self.similarities(ordered) if ordered else {}
        sim_ref = self.save_table(self.folder/'pairs.parquet',pd.DataFrame(
            [(a,b,v) for (a,b),v in sims.items()],columns=['factor','peer','mean_abs_rank']))
        admitted = []
        outcome = {}
        for name in ordered + [n for n in names if n not in ordered]:
            row = locks.loc[name]
            h = int(row.horizon)
            sc = screen.loc[(screen.factor==name)&(screen.horizon==h)]
            cf = confirm.loc[confirm.factor==name]
            status = ('insufficient' if not np.isfinite(row.weak) or (name in tests.index and not tests.loc[name,'days'])
                      else 'screen_failed' if name not in locked else 'confirm_failed')
            nearest = None
            if name in ordered:
                peers = list(self.protocol['prior'])+admitted
                scored = [(p,sims[name,p]) for p in peers if (name,p) in sims]
                nearest = max(scored,key=lambda pair:pair[1]) if scored else None
                if len(scored)!=len(peers):
                    status = 'insufficient'
                elif nearest and nearest[1]>=SIMILARITY:
                    status = 'duplicate'
                else:
                    status = 'admitted'
                    admitted.append(name)
            outcome[name] = dict(self.panel.hypotheses[name],status=status,horizon=h,
                screen=clean_table(aggregate(sc))[0],screen_stability=stability(sc),
                confirm=(clean_table(aggregate(cf))[0] if len(cf) else None),confirm_stability=stability(cf),
                nearest=list(nearest) if nearest else None)
        daily_ref = self.save_table(self.folder/'daily.parquet',pd.concat(
            [screen.assign(stage='screen'),confirm.assign(stage='confirm')],ignore_index=True))
        # Publish the same 178 partitions that provide the inputs for future train/replay.
        panels, lab = {},{}
        for m in sorted(self.panel.market['months']):
            panels[m] = self.panel.partition(m)['data']
            lab[m] = self.labels.partition(m)['data']
            self.update(stage='publish',month=m,accepted=len(admitted))
        record = dict(kind='single_factor_mining_v1',protocol=self.protocol,study=self.id,admitted=admitted,
                      factors=outcome,screen_cells=clean_table(screen_summary),daily=daily_ref,similarities=sim_ref,
                      panels=panels,labels=lab,locked=locked)
        frozen_json(self.folder/'release.json',record)
        ref = file_reference(self.settings,self.folder/'release.json')
        _replace(state_dir(self.settings)/'latest.json',ref)
        self.update(state='complete' if len(admitted)>=TARGET else 'more_candidates_needed',stage='published',
                    accepted=len(admitted),release=ref)
        return ref,record


def dispatch(settings,action,horizons):
    if action=='status':
        print(json.dumps(read_status(settings),ensure_ascii=False,indent=2))
        return
    if action=='compare':
        from .mining_comparison import compare
        compare(settings)
        return
    with exclusive_file_lock(state_dir(settings)/'worker.lock',timeout=1):
        from .mining_extensions import extension
        batch=1
        while batch==1 or extension(batch):
            study=Study(settings,horizons,batch)
            try:
                if (study.folder/'release.json').is_file():
                    ref=file_reference(settings,study.folder/'release.json')
                    _,record=release(settings,ref)
                else:
                    ref,record=study.run()
            except Exception as exc:
                study.update(state='failed',error=str(exc)[:500])
                raise
            if len(record['admitted'])>=TARGET:
                _replace(state_dir(settings)/'latest.json',ref)
                return
            batch+=1
        raise RuntimeError('全部预登记假设已核验，新增有效数仍不足；保留全部结果，需补充不同机制的假设')
