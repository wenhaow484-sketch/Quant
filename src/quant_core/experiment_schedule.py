"""日历驱动的训练日程；候选资格、标签成熟和模型有效期分开。"""
from dataclasses import dataclass, fields
import pandas as pd


@dataclass(frozen=True)
class TrainingSchedule:
    policies: list
    training_start: str
    initial_fit_cutoff: str
    fit_clock: str
    maturity: str
    model_ready_clock: str
    prediction_clock: str
    validity_basis: str
    update_state: str
    static_model: str
    phase_anchor: str
    account_policy: str

    @classmethod
    def from_record(cls, value):
        from .experiment_plan import exact_keys, same_typed_value
        exact_keys(value, [f.name for f in fields(cls)], '训练日程')
        constants = dict(policies=['static', 'expanding_quarterly'],
            fit_clock='previous_market_session_15:01', maturity='strictly_before_fit_cutoff',
            model_ready_clock='signal_day_15:10_assumed', prediction_clock='signal_day_15:15_assumed',
            validity_basis='planned_entry_time', update_state='refit_from_scratch_same_parameters',
            static_model='shared_first_fit', phase_anchor='global_first_entry',
            account_policy='continuous_without_quarter_reset')
        if any(not same_typed_value(value[k], v) for k, v in constants.items()):
            raise ValueError('不支持的更新频率、窗口、成熟或账户规则')
        times = [pd.Timestamp(value[k]) for k in ('training_start', 'initial_fit_cutoff')]
        if any(t.tzinfo is None or t.utcoffset() != pd.Timedelta(hours=8) for t in times) or times[0] >= times[1]:
            raise ValueError('训练起点/截止须为上海时区且有序')
        return cls(**value)


def resolve_schedule(plan, calendar, data_days):
    schedule = TrainingSchedule.from_record(plan.training_schedule)
    calendar = pd.DatetimeIndex(calendar)
    if not calendar.is_unique or not calendar.is_monotonic_increasing:
        raise ValueError('市场日历重复或无序')
    days = calendar[(calendar >= plan.boundaries[2].tz_localize(None))
        & (calendar < plan.boundaries[3].tz_localize(None)) & (calendar <= data_days[-1])]
    if len(days) <= plan.backtest.hold_market_days or calendar.get_loc(days[0]) == 0:
        raise ValueError('缺少首个信号或完整持仓上下文')
    rows = []
    for quarter in days.to_period('Q').unique():
        inside = days[days.to_period('Q') == quarter]
        signal = calendar[calendar.get_loc(inside[0])-1]
        cutoff = (signal+pd.Timedelta(hours=15, minutes=1)).tz_localize('Asia/Shanghai')
        row = dict(version_index=len(rows), quarter=str(quarter), training_start=schedule.training_start,
            fit_cutoff=cutoff.isoformat(), signal_date=str(signal.date()),
            simulated_model_ready_at=(cutoff+pd.Timedelta(minutes=9)).isoformat(),
            simulated_first_prediction_at=(cutoff+pd.Timedelta(minutes=14)).isoformat(),
            prediction_valid_from=(inside[0]+pd.Timedelta(hours=9, minutes=30)).tz_localize('Asia/Shanghai').isoformat(),
            last_entry_date=str(inside[-1].date()), market_days=len(inside),
            complete_quarter=bool(quarter.end_time.normalize() <= data_days[-1]),
            timing_status='historical_availability_assumption_not_observed_PIT')
        rows.append(row)
    for i, row in enumerate(rows):
        row['prediction_valid_to'] = rows[i+1]['prediction_valid_from'] if i+1 < len(rows) else plan.boundaries[3].isoformat()
    if rows[0]['fit_cutoff'] != schedule.initial_fit_cutoff:
        raise ValueError('初始fit_cutoff不对应首次入场的前一市场信号日')
    return rows


def supervised_at(frame, training_start, fit_cutoff):
    """只从基础候选中选当时已成熟的监督行；新增特征NaN不删样本。"""
    start, cutoff = pd.Timestamp(training_start), pd.Timestamp(fit_cutoff)
    return (frame.scorable & frame.earliest_decision_at.ge(start) & frame.earliest_decision_at.lt(cutoff)
        & frame.feature_available_at.lt(cutoff) & frame.label_open_post_valid_20
        & frame.label_open_post_20.notna() & frame.label_open_post_available_at_20.lt(cutoff))


def model_index_for_decisions(decisions, schedule, policy):
    if policy not in ('static', 'expanding_quarterly'):
        raise ValueError('未知更新策略')
    chosen = pd.Series(-1, index=decisions.index, dtype='int64')
    for row in schedule:
        inside = decisions.ge(pd.Timestamp(row['prediction_valid_from'])) & decisions.lt(pd.Timestamp(row['prediction_valid_to']))
        if (inside & chosen.ge(0)).any():
            raise ValueError('同一日存在多个有效模型版本')
        chosen.loc[inside] = row['version_index'] if policy == 'expanding_quarterly' else 0
    if chosen.lt(0).any():
        raise ValueError('预测日没有有效模型版本，不能沿用旧结果')
    return chosen


def validate_fixed_quarterly_study(plan, baseline):
    """固定研究设计验收，与通用日程类型校验分开。"""
    from .experiment_plan import BASE_FEATURES, ModelSpec
    if plan.schema_version != 2 or plan.models != (
            ModelSpec('M0', BASE_FEATURES), ModelSpec('M1', BASE_FEATURES+('realized_vol_20',))):
        raise ValueError('本研究固定为M0/M1乘static/expanding_quarterly四格')
    if (plan.training['parameters'] != baseline['spec']['model_parameters']
            or plan.training['rounds'] != baseline['num_boost_round']):
        raise ValueError('固定季度研究不得同时更改模型参数或轮数')
