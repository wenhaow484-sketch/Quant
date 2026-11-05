"""小型研究方案的严格配置；字段、金融约定和来源都不能隐式补齐。"""
from copy import deepcopy
from dataclasses import dataclass, fields
import json
import math
from pathlib import Path, PurePosixPath
import re

import pandas as pd

from .backtest_contract import BacktestContract, comparison_contracts
from .bulk_month import fingerprint

BASE_FEATURES = ('mom_5', 'mom_10', 'mom_20')
EXTRA_FEATURES = ('realized_vol_20', 'amount_ratio_5_20')
FEATURE_VERSION = 'price-volume-market-clock-v1'
FEATURE_DEFINITIONS = {
    'realized_vol_20': dict(version=1, prices=21, returns=20, ddof=1, annualization=252,
        formula='std_sample(close_post[T-19:T]/close_post[T-20:T-1]-1)*sqrt(252)',
        unit='annualized_decimal_volatility'),
    'amount_ratio_5_20': dict(version=1, recent=5, previous=20, total_sessions=25,
        formula='ln(mean(amount_cny[T-4:T])/mean(amount_cny[T-24:T-5]))', unit='natural_log_ratio'),
}
PARAMETER_KEYS = {'objective', 'tree_method', 'device', 'max_depth', 'eta', 'min_child_weight',
                  'subsample', 'colsample_bytree', 'seed', 'nthread', 'max_bin'}


def exact_keys(value, expected, name):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise ValueError(f'{name}字段缺失或未知；不允许静默默认')


def same_typed_value(value, expected):
    if type(value) is not type(expected):
        return False
    if isinstance(expected, dict):
        return set(value) == set(expected) and all(same_typed_value(value[k],v) for k,v in expected.items())
    if isinstance(expected, list):
        return len(value) == len(expected) and all(same_typed_value(a,b) for a,b in zip(value,expected))
    return value == expected


def checked_reference(value):
    exact_keys(value, ('path', 'sha256'), '冻结引用')
    path, digest = value['path'], value['sha256']
    if (not isinstance(path, str) or not path or '\\' in path or ':' in path
            or PurePosixPath(path).is_absolute() or '..' in PurePosixPath(path).parts
            or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)):
        raise ValueError('冻结引用必须为数据仓库内相对路径及明确SHA-256')


def checked_parameters(value):
    exact_keys(value, PARAMETER_KEYS, 'XGBoost参数')
    if any(value[k] != v for k, v in dict(objective='reg:squarederror', tree_method='hist', device='cpu').items()):
        raise ValueError('只支持CPU hist平方误差回归')
    for key, lo, hi in [('max_depth', 1, 12), ('nthread', 1, 8), ('max_bin', 2, 512), ('seed', 0, 2**31-1)]:
        if type(value[key]) is not int or not lo <= value[key] <= hi:
            raise ValueError(f'不支持的整数模型参数 {key}')
    for key, lo, hi in [('eta', 0, 1), ('min_child_weight', 0, 1e6), ('subsample', 0, 1), ('colsample_bytree', 0, 1)]:
        v = value[key]
        if type(v) not in (int, float) or not math.isfinite(v) or not lo < v <= hi:
            raise ValueError(f'不支持的比例/权重模型参数 {key}')


@dataclass(frozen=True)
class ModelSpec:
    name: str
    feature_names: tuple[str, ...]

    @classmethod
    def from_record(cls, value):
        exact_keys(value, ('name', 'feature_names'), '模型')
        name, names = value['name'], value['feature_names']
        if not isinstance(name, str) or not re.fullmatch('[A-Za-z][A-Za-z0-9_-]{0,31}', name):
            raise ValueError('模型名称无效')
        if (not isinstance(names, list) or not 3 <= len(names) <= 5
                or any(not isinstance(n, str) for n in names) or len(names) != len(set(names))
                or not set(BASE_FEATURES).issubset(names) or not set(names).issubset(BASE_FEATURES+EXTRA_FEATURES)):
            raise ValueError('必须按名称选择原三动量及已支持的扩展特征')
        return cls(name, tuple(names))


@dataclass(frozen=True)
class ExperimentPlan:
    schema_version: int
    name: str
    revision: int
    parent_plan: dict | None
    revision_reason: str
    inputs: dict
    dates: dict
    features: dict
    label: dict
    training: dict
    models: tuple[ModelSpec, ...]
    backtest: BacktestContract
    phases: tuple[int, ...]
    evaluation: dict
    output: dict
    training_schedule: dict | None = None
    references: dict | None = None

    @classmethod
    def from_record(cls, value):
        version = value.get('schema_version') if isinstance(value, dict) else None
        names = [f.name for f in fields(cls) if version == 2 or f.name not in ('training_schedule', 'references')]
        exact_keys(value, names, '实验方案')
        if type(version) is not int or version not in (1, 2):
            raise ValueError('不支持的实验schema')
        if not isinstance(value['name'], str) or not re.fullmatch('[a-z][a-z0-9_-]{0,63}', value['name']):
            raise ValueError('实验名称须为有界标识')
        if type(value['revision']) is not int or value['revision'] < 1 or not isinstance(value['revision_reason'], str) or not value['revision_reason'].strip():
            raise ValueError('方案修订须有明确编号和原因')
        if value['parent_plan'] is not None:
            checked_reference(value['parent_plan'])
        elif value['revision'] != 1:
            raise ValueError('修订方案须引用不可变父方案')
        inputs = value['inputs']
        exact_keys(inputs, ('baseline', 'legacy_review', 'corrected_comparison', 'acceptance'), '输入')
        for ref in inputs.values():
            checked_reference(ref)
        dates = value['dates']
        exact_keys(dates, ('signal_start', 'signal_end', 'data_end', 'train_start', 'validation_start',
            'diagnostic_start', 'diagnostic_end', 'split_basis', 'context_policy'), '日期')
        if dates['split_basis'] != 'planned_entry_time' or dates['context_policy'] != 'retain_boundary_nulls_with_reasons':
            raise ValueError('不支持的切分或上下文规则')
        for key in ('signal_start', 'signal_end', 'data_end'):
            if not isinstance(dates[key], str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', dates[key]):
                raise ValueError('信号及数据日期须为YYYY-MM-DD')
            pd.Timestamp(dates[key])
        if not dates['signal_start'] <= dates['signal_end'] <= dates['data_end']:
            raise ValueError('信号日期超出数据截止日')
        bounds = [pd.Timestamp(dates[k]) for k in ('train_start', 'validation_start', 'diagnostic_start', 'diagnostic_end')]
        if any(b.tzinfo is None or b.utcoffset() != pd.Timedelta(hours=8) for b in bounds) or any(a >= b for a, b in zip(bounds, bounds[1:])):
            raise ValueError('阶段边界须为上海时区且严格递增')
        feature = value['features']
        exact_keys(feature, ('version', 'definitions', 'base_source', 'missing_policy', 'availability', 'outlier_policy'), '特征')
        expected = dict(version=FEATURE_VERSION, definitions=FEATURE_DEFINITIONS, base_source='frozen_mart_unchanged',
            missing_policy='xgboost_nan_preserve_base_pool', availability='signal_day_15:01_assumed', outlier_policy='retain_raw_no_clipping')
        if not same_typed_value(feature, expected):
            raise ValueError('不支持的特征定义、缺失处理或截尾规则')
        label = value['label']
        if label != dict(name='label_open_post_20', horizon=20, maturity='label_open_post_available_at_20',
                valid='label_open_post_valid_20', reason='label_open_post_status_20', policy='frozen_fixed_market_dates_unchanged') or type(label.get('horizon')) is not int:
            raise ValueError('本入口仅支持原固定20市场日标签')
        training = value['training']
        exact_keys(training, ('parameters', 'rounds', 'dtype', 'matrix', 'row_order', 'repeat_fit', 'baseline_check'), '训练')
        checked_parameters(training['parameters'])
        if type(training['rounds']) is not int or not 1 <= training['rounds'] <= 2000:
            raise ValueError('训练轮数超出支持范围')
        if (training['dtype'] != 'float32' or training['matrix'] != 'QuantileDMatrix'
                or training['row_order'] != 'month_then_frozen_mart_row_order' or training['repeat_fit'] is not True
                or training['baseline_check'] not in ('required_exact', 'reference_only_changed_design')):
            raise ValueError('不支持的训练输入或复现约定')
        if not isinstance(value['models'], list) or not value['models']:
            raise ValueError('需要明确模型列表')
        models = tuple(ModelSpec.from_record(m) for m in value['models'])
        if len({m.name for m in models}) != len(models) or models[0] != ModelSpec('M0', BASE_FEATURES):
            raise ValueError('模型名须唯一，首个对照M0须为原三动量')
        backtest = BacktestContract.from_record(value['backtest'])
        if backtest != comparison_contracts()['C']:
            raise ValueError('本入口必须显式采用已校正C契约；其他金融规则尚未支持')
        if value['phases'] != list(range(backtest.rebalance_interval)) or any(type(p) is not int for p in value['phases']):
            raise ValueError('须报告全部相位，不能搜索最优相位')
        evaluation = value['evaluation']
        expected_evaluation = dict(top_n=[4, 10, 20, 50], quintiles=5, rank_ic='average_ties_on_raw_score',
            block_lengths=[21, 42], bootstrap_repeats=4000, bootstrap_seed=20261103, historical_diagnostic=True)
        if version == 2:
            expected_evaluation.update(pairs=[['M1_static','M0_static'],['M1_expanding_quarterly','M0_expanding_quarterly'],
                ['M0_expanding_quarterly','M0_static'],['M1_expanding_quarterly','M1_static']],
                interaction='volatility_increment_expanding_minus_static', grouping='planned_entry_quarter_and_year')
        if not same_typed_value(evaluation, expected_evaluation):
            raise ValueError('不支持的评价/区块抽样配置')
        if value['output'] != dict(namespace='price_volume_experiments_v1' if version == 1 else 'quarterly_experiments_v1',
                format='parquet_ubj', publication='manifest_last', provenance='sha256_git_environment',
                prediction_stages=['validation', 'diagnostic'] if version == 1 else ['diagnostic']):
            raise ValueError('不支持的输出或发布约定')
        if version == 2:
            from .experiment_schedule import TrainingSchedule
            TrainingSchedule.from_record(value['training_schedule'])
            refs = value['references']
            exact_keys(refs, ('legacy_experiments', 'reference_dataset'), '研究参照')
            checked_reference(refs['reference_dataset'])
            if not isinstance(refs['legacy_experiments'], list) or not refs['legacy_experiments']:
                raise ValueError('需要显式保留legacy实验引用')
            for ref in refs['legacy_experiments']:
                checked_reference(ref)
            if (training['baseline_check'] != 'reference_only_changed_design'
                    or value['training_schedule']['initial_fit_cutoff'] != dates['validation_start']
                    or value['training_schedule']['training_start'] != dates['train_start']):
                raise ValueError('训练日程与初始成熟截止/起点冲突')
        return cls(**(deepcopy(value) | dict(models=models, backtest=backtest, phases=tuple(value['phases']))))

    @property
    def boundaries(self):
        return [pd.Timestamp(self.dates[k]) for k in ('train_start', 'validation_start', 'diagnostic_start', 'diagnostic_end')]

    @property
    def plan_hash(self):
        return fingerprint(self.record())

    def record(self):
        value = {f.name: deepcopy(getattr(self, f.name)) for f in fields(self)}
        if self.schema_version == 1:
            value.pop('training_schedule')
            value.pop('references')
        value.update(models=[dict(name=m.name, feature_names=list(m.feature_names)) for m in self.models],
                     backtest=self.backtest.record(), phases=list(self.phases))
        return value

    def model(self, name):
        matches = [m for m in self.models if m.name == name]
        if len(matches) != 1:
            raise ValueError('模型不属于已注册方案')
        return matches[0]


def load_plan(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'配置重复字段 {key}')
            result[key] = value
        return result
    return ExperimentPlan.from_record(json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=unique))
