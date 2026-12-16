"""实验输入与预注册：只沿冻结引用读取，不以当前采集台账选版本。"""
from datetime import datetime, timezone
import json
from pathlib import Path
import os
import subprocess
import math

import numpy as np
import pandas as pd

from .infra.hashing import fingerprint
from .config import within_root
from .experiment_plan import load_plan
from .frozen_inputs import frozen_history_inputs
from .frozen_source import verify_frozen_source
from .infra.artifacts import json_new
from .infra.hashing import sha256
from .infra.artifacts import file_reference
from .open_returns import window_requirements
from .replay_inputs import FrozenReader


def json_values(value):
    """数值统计的JSON边界；未知值保留NULL，不改动持久化预测精度。"""
    if isinstance(value, dict):
        return {str(k):json_values(v) for k,v in value.items()}
    if isinstance(value, (list,tuple,np.ndarray)):
        return [json_values(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    if value is pd.NA or value is pd.NaT or isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (pd.Timestamp,datetime,Path)):
        return str(value)
    return value


def plan_directory(settings, plan):
    return settings.warehouse/'models'/plan.output['namespace']/'plans'/plan.plan_hash


def register_plan(settings, path):
    plan = load_plan(path)
    # 注册只冻结设计和明确父来源，尚不宣称数据/实验验收成功。
    reader = FrozenReader(settings)
    for ref in plan.inputs.values():
        reader.json(ref)
    if plan.schema_version == 2:
        for ref in [*plan.references['legacy_experiments'], plan.references['reference_dataset']]:
            reader.json(ref)
    directory = plan_directory(settings, plan)
    directory.mkdir(parents=True, exist_ok=True)
    config_path = directory/'plan.json'
    registration = directory/'registration.json'
    if registration.exists():
        require_registered(settings, plan)
        return registration
    if config_path.exists():
        if json.loads(config_path.read_text(encoding='utf-8')) != plan.record():
            raise ValueError('中断注册的方案文件冲突')
    else:
        json_new(config_path, plan.record())
    if plan.parent_plan:
        parent = reader.json(plan.parent_plan)
        if parent.get('schema_version') not in (1, 2) or parent.get('revision', 0) >= plan.revision:
            raise ValueError('父方案或修订顺序不符')
    repo = Path(__file__).resolve().parents[2]
    extra = {}
    if plan.schema_version == 2:
        from .experiment_schedule import resolve_schedule, validate_fixed_quarterly_study
        bundle = ExperimentInputs(settings, plan)
        validate_fixed_quarterly_study(plan, bundle.baseline)
        schedule = resolve_schedule(plan, bundle.calendar, bundle.data_days)
        schedule_path = directory/'resolved_schedule.json'
        if schedule_path.exists():
            if json.loads(schedule_path.read_text(encoding='utf-8')) != schedule:
                raise ValueError('已注册模型更新时间冲突')
        else:
            json_new(schedule_path, schedule)
        extra['resolved_schedule'] = file_reference(settings, schedule_path)
        design_path = repo/'docs'/'quarterly_experiment_design.md'
        archived_design = directory/'evaluation_design.md'
        if archived_design.exists():
            if sha256(archived_design) != sha256(design_path):
                raise ValueError('中断注册的评价设计发生变化')
        else:
            with archived_design.open('xb') as f:
                f.write(design_path.read_bytes())
        extra['evaluation_design'] = file_reference(settings, archived_design)
    json_new(registration, dict(kind='price_volume_plan_registration_v1' if plan.schema_version == 1 else 'scheduled_plan_registration_v1', status='registered_not_evaluated',
        plan_hash=plan.plan_hash, plan=file_reference(settings, config_path), configuration_file_sha256=sha256(path),
        registered_at=datetime.now(timezone.utc).isoformat(),
        git_commit=subprocess.check_output(['git', 'rev-parse', 'HEAD'], env=dict(os.environ), cwd=repo, text=True).strip(),
        note='Fixed before feature audit and new model results; amendments require a new plan and reason.', **extra))
    return registration


def require_registered(settings, plan):
    path = plan_directory(settings, plan)/'registration.json'
    value = json.loads(path.read_text(encoding='utf-8'))
    reader = FrozenReader(settings)
    kind = 'price_volume_plan_registration_v1' if plan.schema_version == 1 else 'scheduled_plan_registration_v1'
    if (value.get('kind') != kind or value.get('plan_hash') != plan.plan_hash
            or reader.json(value['plan']) != plan.record()):
        raise ValueError('方案未经匹配预注册，禁止计算新结果')
    if plan.schema_version == 2:
        reader.json(value['resolved_schedule'])
        reader.file(value['evaluation_design'])
    return file_reference(settings, path)


class ExperimentInputs:
    def __init__(self, settings, plan):
        self.settings, self.plan = settings, plan
        self.reader = FrozenReader(settings)
        self.baseline = self.reader.json(plan.inputs['baseline'])
        self.review = self.reader.json(plan.inputs['legacy_review'])
        self.comparison = self.reader.json(plan.inputs['corrected_comparison'])
        if (self.baseline.get('kind') != 'xgb_open20_baseline_v1' or self.baseline.get('research_ready') is not False
                or self.review['source'] != plan.inputs['baseline'] or self.review['acceptance'] != plan.inputs['acceptance']
                or self.baseline['acceptance'] != plan.inputs['acceptance'] or self.review['partitions'] != self.baseline['partitions']
                or self.comparison.get('status') != 'complete' or self.comparison.get('kind') != 'backtest_contract_comparison_v1'
                or self.comparison['review'] != plan.inputs['legacy_review']
                or self.comparison['configuration']['groups']['C'] != plan.backtest.record()):
            raise ValueError('模型、Mart、验收或C契约的冻结来源冲突')
        self.provenance = verify_frozen_source(self.baseline, mode='recalculate')
        self.history, self.periods, _, self.calendar, self.snapshot = frozen_history_inputs(settings, plan.inputs['acceptance'])
        self.history['_acceptance_ref'] = plan.inputs['acceptance']
        self.reader.json(plan.inputs['acceptance'])
        for ref in self.snapshot['quality_references']:
            self.reader.json(ref)
        for ref in self.snapshot['calendar_references']:
            self.reader.calendar(ref)
        coverage = [pd.Timestamp(r['trade_date']) for p in self.periods for r in self.history['monthly'][p]['daily_coverage']]
        self.data_days = pd.DatetimeIndex(coverage)
        dates = plan.dates
        if (pd.Timestamp(dates['data_end']) != self.data_days[-1]
                or pd.Timestamp(dates['signal_start']) not in self.data_days
                or pd.Timestamp(dates['signal_end']) not in self.data_days):
            raise ValueError('实际截止或信号边界不属于所选冻结数据的市场日')
        if (plan.boundaries[0].tz_localize(None) > pd.Timestamp(dates['signal_start'])
                or plan.boundaries[2].tz_localize(None) > pd.Timestamp(dates['signal_end'])):
            raise ValueError('研究信号范围无法覆盖声明的训练及诊断阶段')
        backtest_days = self.calendar[(self.calendar >= plan.boundaries[2].tz_localize(None))
            & (self.calendar < plan.boundaries[3].tz_localize(None)) & (self.calendar <= self.data_days[-1])]
        if len(backtest_days) <= plan.backtest.hold_market_days:
            raise ValueError('诊断区间不足一个计划持仓周期')
        prior_signals = self.calendar[self.calendar.get_indexer(backtest_days)-1]
        if prior_signals[0] < pd.Timestamp(dates['signal_start']) or prior_signals[-1] > pd.Timestamp(dates['signal_end']):
            raise ValueError('信号范围不能覆盖声明回测区间的全部前一市场日')
        self.month_refs = {Path(r['path']).stem:r for r in self.baseline['partitions']}
        if set(self.month_refs) != set(self.periods):
            raise ValueError('原Mart月份与明确历史验收冲突')
        self.selected_periods = [p for p in self.periods if dates['signal_start'][:7] <= p <= dates['signal_end'][:7]]
        self.months = {}
        self.mart_paths = {}
        model_dir = Path(plan.inputs['baseline']['path']).parent
        self.original_model = self.reader.file(dict(path=(model_dir/'model.ubj').as_posix(), sha256=self.baseline['model_sha256']))
        self.original_daily = self.reader.file(dict(path=(model_dir/'daily_metrics.parquet').as_posix(), sha256=self.baseline['daily_metrics_sha256']))
        self.original_coverage = self.reader.file(dict(path=(model_dir/'daily_coverage.parquet').as_posix(), sha256=self.baseline['daily_coverage_sha256']))
        from .history_runner import history_catalog
        historical_plan = self.reader.json(self.history['history_plan'])
        self.ledger_before = {p:sha256(p) for p in (settings.state/'api_control.duckdb', history_catalog(settings, historical_plan)) if p.is_file()}

    def month(self, period):
        if period not in self.months:
            month = self.reader.json(self.month_refs[period])
            if month['period'] != period or month['acceptance'] != self.plan.inputs['acceptance'] or month.get('research_ready') is not False:
                raise ValueError('原Mart来源、日期或准入冲突')
            window = window_requirements(self.calendar, period, horizons=tuple(int(h) for h in month['labels']))
            context = self.calendar[self.calendar.strftime('%Y-%m').isin(window['required_months'])]
            if month['calendar_hash'] != fingerprint(context.strftime('%Y%m%d').tolist()):
                raise ValueError('原Mart与冻结日历窗口不一致')
            for ref in month.get('identity_evidence', []):
                self.reader.json(ref)
            self.mart_paths[period] = self.reader.file(month['partition'])
            self.months[period] = month
        return self.months[period], self.mart_paths[period]

    def check_protection(self):
        self.reader.confirm_unchanged()
        if any(sha256(p) != digest for p, digest in self.ledger_before.items()):
            raise ValueError('运行期间原采集/API台账变化')

    def protection_record(self):
        return dict(inputs=list(self.reader.inputs.values()),
            ledgers=[dict(path=p.relative_to(self.settings.warehouse).as_posix(), sha256=h) for p,h in self.ledger_before.items()],
            original_hashes_preserved=True, pandadata_requests=0)


def read_experiment(settings, reference, *, reader=None):
    reader = reader or FrozenReader(settings)
    report = reader.json(reference)
    kinds = {'price_volume_experiment_v1': 1, 'price_volume_comparison_v1': 1,
        'scheduled_experiment_v1': 2, 'scheduled_comparison_v1': 2}
    if report.get('kind') not in kinds or report.get('status') != 'complete' or report.get('research_ready') is not False:
        raise ValueError('不是已验收发布的新实验结果')
    if report.get('schema_version') != kinds[report['kind']] or fingerprint(report['configuration']) != report['plan_hash']:
        raise ValueError('发布配置与方案哈希冲突')
    for ref in report['protection']['inputs']:
        reader.file(ref, data_root=ref.get('root') == 'data_root')
    for ref in report['outputs'].values():
        reader.file(ref)
    return report
