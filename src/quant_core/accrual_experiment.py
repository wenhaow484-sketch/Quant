"""One registered change to the quarterly XGBoost experiment using verified filing amounts."""
import sys
from pathlib import Path
from uuid import uuid4

import duckdb
import numpy as np
import pandas as pd

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT
from .experiment_samples import KEYS
from .financial_filing_subjects import read
from .lab_account import account_run
from .lab_data import LabInputs
from .lab_implementation import capture_source
from .lab_spec import verify
from .lab_store import source_pins
from .lab_training import train
from .infra.artifacts import json_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .quarterly_filing_review import PROTOCOL
from .selection_experiment import paired_net_returns, registered_specs

FACTOR = 'accrual_assets_ttm'


def attach_accrual(frame, source):
    """两个严格指标取自同一公告快照，分母均为同一对正数资产期末余额的均值。"""
    if source.duplicated(KEYS).any():
        raise ValueError('财务面板身份日重复')
    sub = frame.merge(source, on=KEYS, validate='one_to_one', how='left', indicator=True)
    if not sub.pop('_merge').eq('both').all():
        raise ValueError('严格财务发布缺少冻结身份日')
    ready = sub.strict_profit_status.eq('valid') & sub.strict_cash_status.eq('valid')
    clocks = pd.to_datetime(sub.strict_usable_from, utc=True)
    signal = pd.to_datetime(sub.feature_available_at, utc=True)
    decision = pd.to_datetime(sub.decision).dt.tz_localize('Asia/Shanghai').dt.tz_convert('UTC')
    if (ready & ~(clocks.le(signal) & signal.lt(decision) & sub.strict_report_period.notna())).any():
        raise ValueError('严格财务分子在信号日未同时可得')
    value = (sub.strict_profit - sub.strict_cash).where(ready)
    if not np.isfinite(value.loc[ready]).all():
        raise ValueError('已验收字段含非有限数')
    return sub[list(frame.columns)].assign(**{FACTOR:value})


class AccrualInputs(LabInputs):
    def __init__(self, settings, pins, mart):
        super().__init__(settings, pins)
        self.strict = self.reader.json(mart)['months']

    def monthly(self, month, p, *, include_entry_pool=False):
        if FACTOR not in p['factors'] or p.get('candidate_policy') != 'frozen_momentum':
            raise ValueError('应计对照必须沿用冻结的共同候选')
        base = p | {'factors':[f for f in p['factors'] if f != FACTOR]}
        frame = super().monthly(month, base, include_entry_pool=include_entry_pool)
        columns = KEYS + ['strict_profit', 'strict_cash', 'strict_profit_status', 'strict_cash_status',
                          'strict_usable_from', 'feature_available_at', 'strict_report_period']
        with duckdb.connect() as con:
            source = con.read_parquet(str(self.reader.file(self.strict[month]))).project(','.join(columns)).df()
        return attach_accrual(frame, source)


def verify_candidates(reader, left, right):
    if set(left) != set(right):
        raise ValueError('对照评分月份不一致')
    with duckdb.connect() as con:
        for month in sorted(left):
            for name, parts in [('a',left),('b',right)]:
                paths = [str(reader.file(ref)) for ref in parts[month]]
                con.read_parquet(paths).project(','.join(KEYS)).create_view(name, replace=True)
            if con.execute('SELECT * FROM ((FROM a EXCEPT ALL FROM b) UNION ALL (FROM b EXCEPT ALL FROM a)) LIMIT 1').fetchone():
                raise ValueError('对照候选不一致 ' + month)


def run(settings, progress=print):
    design = read(PROTOCOL)
    acc = design['accrual']
    if acc['feature'] != FACTOR:
        raise ValueError('未登记的应计因子')
    selection = read(PROTOCOL.parent / acc['baseline'])
    mart = read(PROTOCOL.parent / design['exploration'])['dataset']
    plan, specs = registered_specs(acc['window'])
    data = AccrualInputs(settings, source_pins(), mart)
    hist_ref = selection[acc['window']]
    ref = data.reader.json(hist_ref)['sources']['XGBoost']
    old = data.reader.json(ref)
    base = old['results'][0]
    p = specs['XGBoost']
    if verify(old['spec']) != p or old['sources'] != data.pins or acc['block_lengths'] != plan['block_lengths']:
        raise ValueError('五因子基线、分块或冻结来源与预登记不符')
    p = p | dict(factors=[*p['factors'], FACTOR], model_name='五因子加应计', candidate_policy='frozen_momentum')
    deps = dict(protocol=sha256(PROTOCOL), mart=mart, baseline=ref, settings=p, implementation=sha256(__file__),
                baseline_plan=hist_ref)
    folder = settings.reports / 'accrual_experiment_v1' / fingerprint(deps)
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / 'manifest.json'
    with exclusive_file_lock(folder / 'run.lock'):
        if manifest.exists():
            for key in ('prediction','account'):
                data.reader.file(read(manifest)[key])
            return manifest
        out = folder / uuid4().hex
        out.mkdir()
        impl = capture_source(out)
        model = train(data, p, out, progress)
        verify_candidates(data.reader, base['prediction']['parts'], model['parts'])
        account = account_run(data, p, model, out, progress)
        if account['contract'] != base['account']['contract']:
            raise ValueError('配对账户交易契约不同')
        with duckdb.connect() as con:
            navs, rank_ic = {}, {}
            for name, pred, acct in [('five',base['prediction'],base['account']), ('six',model,account)]:
                nav = con.read_parquet(str(data.reader.file(acct['outputs']['nav']))).df()
                nav.attrs['initial_cash'] = acct['contract']['initial_cash']
                navs[name] = nav
                ev = con.read_parquet(str(data.reader.file(pred['evaluation']))).df()
                ev = ev.loc[ev.stage.eq('diagnostic')]
                rank_ic[name] = dict(days=int(ev.rank_ic.count()), mean=float(ev.rank_ic.mean()))
        paired = paired_net_returns(navs, plan | {'primary_pairs':[['six','five']]})[0]
        # 其他任务可在仓库内并行开发，只核验本进程实际导入的研究实现。
        for name, mod in list(sys.modules.items()):
            if name.startswith('quant_core.') and getattr(mod,'__file__',None):
                path = Path(mod.__file__).resolve()
                if sha256(path) != impl['files_sha256'].get(path.relative_to(PROJECT_ROOT).as_posix()):
                    raise ValueError('运行期间已加载模块改变 ' + name)
        data.reader.confirm_unchanged()
        records = {}
        for key, item in [('prediction',model), ('account',account), ('implementation',impl)]:
            dest = out / (key + '.json')
            json_new(dest, item)
            records[key] = file_reference(settings, dest)
        json_new(manifest, dict(kind='accrual_experiment_v1', dependencies=deps, **records, paired=paired,
                                rank_ic=rank_ic, coverage=[r for r in model['coverage'] if r['factor']==FACTOR],
                                research_ready=False))
    return manifest
