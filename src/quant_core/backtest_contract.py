"""简单、显式的交易契约；不支持的假设必须拒绝，不能静默回退。"""
from dataclasses import asdict, dataclass, field, fields, replace
import math


@dataclass(frozen=True)
class Execution:
    commission: float
    minimum: float
    stamp: float
    slippage: float
    liquidity: float = .01
    limit_buffer: float = 0.

    def __post_init__(self):
        for name, value in asdict(self).items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f'非法执行参数 {name}')
        if any(getattr(self, k) >= 1 for k in ('commission', 'stamp', 'slippage', 'limit_buffer')) or not 0 < self.liquidity <= 1:
            raise ValueError('比例参数超出范围')

    def fee(self, gross, sell):
        return max(self.minimum, self.commission * gross) + (self.stamp * gross if sell else 0)


SCENARIOS = {
    'gross': Execution(0, 0, 0, 0),
    'base': Execution(.0003, 5, .0005, .001),
    'higher_cost': Execution(.0006, 5, .0005, .003),
    'strict_fill': Execution(.0003, 5, .0005, .001, .001, .01),
}


@dataclass(frozen=True)
class BacktestContract:
    initial_cash: float = 1_000_000.
    max_positions: int = 4
    label_horizon: int = 20
    hold_market_days: int = 20
    rebalance_interval: int = 21
    phase: int = 0
    scenario: str = 'base'
    execution: Execution = field(default_factory=lambda: SCENARIOS['base'])
    weight_policy: str = 'equal_preopen_cash_slots'
    cash_timing: str = 'before_open'
    slot_timing: str = 'before_open'
    reuse_sale_proceeds: bool = False
    buy_cap_multiple: float = 1.03
    buy_cap_rounding: str = 'floor_cent'
    lot_policy: str = 'cn_ordinary_star_v1'
    fill_policy: str = 'daily_open_quote_all_or_none'
    state_policy: str = 'daily_state_proxy_unverified_arrival'
    volume_policy: str = 'legacy_daily_veto'
    tie_policy: str = 'legacy_code'
    tie_salt: str = 'quant-top4-tie-v1'
    refill_failed_buys: bool = False
    exit_policy: str = 'retry_daily_keep_slot'
    delisting_policy: str = 'keep_position_recovery_unknown'
    terminal_policy: str = 'last_trusted_post_close'
    return_policy: str = 'post_adjusted_economic_exposure_no_extra_dividend'
    incomplete_cycle_policy: str = 'do_not_start'

    def __post_init__(self):
        for key in ('max_positions', 'label_horizon', 'hold_market_days', 'rebalance_interval'):
            if type(getattr(self, key)) is not int or getattr(self, key) <= 0:
                raise ValueError(f'{key} 必须为正整数')
        if type(self.phase) is not int or not 0 <= self.phase < self.rebalance_interval:
            raise ValueError('phase 必须位于调仓间隔内')
        for key in ('initial_cash', 'buy_cap_multiple'):
            value = getattr(self, key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f'{key} 必须为有限正数')
        if not isinstance(self.execution, Execution) or self.scenario not in SCENARIOS:
            raise ValueError('执行配置或情景标识无效')
        if self.volume_policy not in ('legacy_daily_veto', 'posttrade_only'):
            raise ValueError('未支持的成交量规则')
        if self.tie_policy not in ('legacy_code', 'stable_identity_hash'):
            raise ValueError('未支持的并列规则')
        if self.incomplete_cycle_policy not in ('do_not_start', 'continuous'):
            raise ValueError('未支持的期末开仓口径')
        if not isinstance(self.tie_salt, str) or not self.tie_salt or len(self.tie_salt) > 128:
            raise ValueError('固定 salt 必须为非空且有界文本')
        supported = dict(weight_policy='equal_preopen_cash_slots', cash_timing='before_open',
            slot_timing='before_open', buy_cap_rounding='floor_cent', lot_policy='cn_ordinary_star_v1',
            fill_policy='daily_open_quote_all_or_none', state_policy='daily_state_proxy_unverified_arrival',
            exit_policy='retry_daily_keep_slot', delisting_policy='keep_position_recovery_unknown',
            terminal_policy='last_trusted_post_close',
            return_policy='post_adjusted_economic_exposure_no_extra_dividend')
        for key, expected in supported.items():
            if getattr(self, key) != expected:
                raise ValueError(f'未支持的配置 {key}')
        if self.reuse_sale_proceeds is not False or self.refill_failed_buys is not False:
            raise ValueError('暂不支持同日回款复投或失败补位')

    def record(self):
        return asdict(self)

    @classmethod
    def from_record(cls, record):
        if set(record) != {f.name for f in fields(cls)}:
            raise ValueError('契约必须显式记录全部字段，不能缺失或增加未知字段')
        if not isinstance(record['execution'], dict) or set(record['execution']) != {f.name for f in fields(Execution)}:
            raise ValueError('执行契约必须显式记录全部字段，不能从默认值补齐')
        values = dict(record)
        values['execution'] = Execution(**values['execution'])
        try:
            return cls(**values)
        except TypeError as error:
            raise ValueError('契约存在缺失或未知字段') from error


def comparison_contracts():
    """查看对照结果前固定；A→B仅量时序，B→C仅同分次级排序。"""
    legacy = BacktestContract()
    timing = replace(legacy, volume_policy='posttrade_only')
    return {'A': legacy, 'B': timing, 'C': replace(timing, tie_policy='stable_identity_hash')}
