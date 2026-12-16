"""盘前模拟账户的纯值对象。金额以元计，费率与回撤均为小数，股数以股计。"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, fields, replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from .infra.hashing import fingerprint

CHINA = timezone(timedelta(hours=8))
CENT = Decimal("0.01")
ZERO = Decimal("0.00")
RISK_LIMIT = Decimal("0.10")


def as_day(value) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
        return date.fromisoformat(value)
    raise ValueError("day must be a date or YYYY-MM-DD")


def as_time(value) -> datetime:
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
        raise ValueError("timestamp requires a timezone")
    return stamp.astimezone(CHINA)


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError("invalid numeric input")
    try:
        result = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("invalid number") from error
    if not result.is_finite() or result < 0:
        raise ValueError("nonnegative finite number required")
    return result


def cents(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def money(value, *, positive=False):
    amount = _number(value)
    if amount > Decimal("1e18") or amount != cents(amount) or (positive and not amount):
        raise ValueError("amount must have cent precision and be in range")
    return cents(amount)


def _count(value, *, positive=False):
    if type(value) is not int or not int(positive) <= value <= 10**13:
        raise ValueError("invalid share or position count")


def _code(code):
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code):
        raise ValueError("expected a six-digit exchange-qualified code")


def _identifier(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("empty identifier")


def _json(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (tuple, list)):
        return [_json(item) for item in value]
    if isinstance(value, dict):
        return {key: _json(item) for key, item in value.items()}
    return value


def digest(value):
    return fingerprint(_json(asdict(value)))


@dataclass(frozen=True)
class Terms:
    """调用方按模拟成交日传入费率。evidence 记录费率依据，缺省只作假设。"""

    commission: Decimal
    minimum: Decimal
    stamp: Decimal
    transfer: Decimal
    slippage: Decimal
    participation: Decimal
    evidence: str | None = None

    def __post_init__(self):
        if self.evidence is not None:
            _identifier(self.evidence)
        object.__setattr__(self, "minimum", money(self.minimum))
        for name in ("commission", "stamp", "transfer", "slippage", "participation"):
            value = _number(getattr(self, name))
            if not (0 < value <= 1 if name == "participation" else value < 1):
                raise ValueError(f"invalid rate {name}")
            object.__setattr__(self, name, value)

    def stressed(self):
        """压力路径从相同初始状态独立推进，不能复用基础路径后续持仓。"""
        return replace(self, slippage=self.slippage * 2, participation=self.participation / 2)


@dataclass(frozen=True)
class Intent:
    code: str
    side: str
    shares: int
    limit_price: Decimal

    def __post_init__(self):
        _code(self.code)
        if self.side not in ("buy", "sell"):
            raise ValueError("invalid side")
        _count(self.shares, positive=True)
        object.__setattr__(self, "limit_price", money(self.limit_price, positive=True))


def _market(item):
    object.__setattr__(item, "day", as_day(item.day))
    for name in ("is_st", "suspended", "action_clear", "verified"):
        flag = getattr(item, name)
        if flag is not None and type(flag) is not bool:
            raise ValueError(f"invalid {name}")
    for name in ("security_id", "evidence"):
        if getattr(item, name) is not None:
            _identifier(getattr(item, name))
    for name in ("limit_up", "limit_down", "reference"):
        if getattr(item, name) is not None:
            object.__setattr__(item, name, money(getattr(item, name), positive=True))
    if item.limit_up and item.limit_down and item.limit_up <= item.limit_down:
        raise ValueError("invalid daily limits")
    if item.reference and (
        (item.limit_up and item.reference > item.limit_up)
        or (item.limit_down and item.reference < item.limit_down)
    ):
        raise ValueError("reference outside daily limits")


@dataclass(frozen=True)
class State:
    """订单日盘前状态。available_at 取各输入可得、接收、验收的最晚时刻。

    verified 须覆盖身份、普通价格、单位、停复牌和公司行动。max_buy_shares 只能
    使用此前的量额证据。历史对照可用前日结算股数，前瞻卖出须提供可卖数量。
    """

    day: date
    available_at: datetime | None
    is_st: bool | None
    suspended: bool | None
    limit_up: Decimal | None
    limit_down: Decimal | None
    reference: Decimal | None
    max_buy_shares: int | None
    verified: bool = False
    sellable_shares: int | None = None
    security_id: str | None = None
    action_clear: bool | None = None
    evidence: str | None = None

    def __post_init__(self):
        _market(self)
        if self.available_at is not None:
            object.__setattr__(self, "available_at", as_time(self.available_at))
        for value in (self.max_buy_shares, self.sellable_shares):
            if value is not None:
                _count(value)


@dataclass(frozen=True)
class Auction:
    """事后输入。价量限经核验的开盘集合竞价，close 仅用于收盘估值。

    volume_shares=None 表示缺证，0 表示已核实无成交。缺少可信收盘价时传 None。
    禁止用日线开盘价、全天量、推算复权股数替代。
    """

    day: date
    price: Decimal | None
    volume_shares: int | None
    close: Decimal | None
    is_st: bool | None
    suspended: bool | None
    limit_up: Decimal | None
    limit_down: Decimal | None
    reference: Decimal | None
    verified: bool = False
    security_id: str | None = None
    action_clear: bool | None = None
    evidence: str | None = None

    def __post_init__(self):
        _market(self)
        if self.volume_shares is not None:
            _count(self.volume_shares)
        for name in ("price", "close"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, money(value, positive=True))


@dataclass(frozen=True)
class Position:
    code: str
    shares: int
    mark: Decimal
    marked_on: date | None
    security_id: str | None = None
    pending_exit: int = 0
    quarantined: bool = False

    def __post_init__(self):
        _code(self.code)
        _count(self.shares, positive=True)
        _count(self.pending_exit)
        if self.pending_exit > self.shares or type(self.quarantined) is not bool:
            raise ValueError("invalid position")
        if self.security_id is not None:
            _identifier(self.security_id)
        object.__setattr__(self, "mark", money(self.mark, positive=True))
        if self.marked_on is not None:
            object.__setattr__(self, "marked_on", as_day(self.marked_on))

    @property
    def value(self):
        return self.mark * self.shares


@dataclass(frozen=True)
class Account:
    """一日结算后的不可变快照。停牌保留最后可信标价，压力估值将陈旧持仓置零。"""

    as_of: date
    cash: Decimal
    peak: Decimal
    max_drawdown: Decimal
    positions: tuple[Position, ...] = ()
    mode: str = "historical"
    max_positions: int | None = None
    chain: str = ""

    def __post_init__(self):
        object.__setattr__(self, "as_of", as_day(self.as_of))
        object.__setattr__(self, "cash", money(self.cash))
        object.__setattr__(self, "peak", money(self.peak, positive=True))
        object.__setattr__(self, "max_drawdown", _number(self.max_drawdown))
        if self.mode not in ("historical", "prospective"):
            raise ValueError("invalid mode")
        if self.max_positions is not None:
            _count(self.max_positions, positive=True)
            if len(self.positions) > self.max_positions:
                raise ValueError("account exceeds available slots")
        if not isinstance(self.positions, tuple) or not all(isinstance(p, Position) for p in self.positions):
            raise ValueError("expected immutable positions")
        for key in (lambda p: p.code, lambda p: p.security_id or p.code):
            if len(set(map(key, self.positions))) != len(self.positions):
                raise ValueError("duplicate holdings")
        if any(p.marked_on and p.marked_on > self.as_of for p in self.positions):
            raise ValueError("future mark")
        if self.peak < self.equity or not self.drawdown <= self.max_drawdown <= 1:
            raise ValueError("invalid high-water mark or drawdown")
        if not isinstance(self.chain, str) or (self.chain and not re.fullmatch("[a-f0-9]{64}", self.chain)):
            raise ValueError("invalid settlement hash")

    @classmethod
    def start(cls, cash, as_of, mode="historical", *, max_positions=None):
        return cls(as_of, cash, cash, ZERO, mode=mode, max_positions=max_positions)

    @property
    def equity(self):
        return self.cash + sum(p.value for p in self.positions)

    @property
    def stale_value(self):
        return sum((p.value for p in self.positions if p.marked_on != self.as_of or p.quarantined), ZERO)

    @property
    def stress_equity(self):
        return self.equity - self.stale_value

    @property
    def drawdown(self):
        return (self.peak - self.equity) / self.peak

    @property
    def risk_rejected(self):
        return self.max_drawdown > RISK_LIMIT

    @property
    def increase_blocked(self):
        return self.risk_rejected or self.drawdown >= RISK_LIMIT or bool(self.stale_value)

    def to_dict(self):
        data = _json(asdict(self))
        return {"schema": "premarket_account_v1", "account": data, "sha256": fingerprint(data)}

    @classmethod
    def from_dict(cls, record):
        """恢复经摘要校验的快照。外部归档还须独立核对版本及上一结算哈希。"""
        if set(record) != {"schema", "account", "sha256"} or record["schema"] != "premarket_account_v1":
            raise ValueError("unknown checkpoint format")
        data = dict(record["account"])
        if set(data) != {f.name for f in fields(cls)} or fingerprint(data) != record["sha256"]:
            raise ValueError("account checkpoint mismatch")
        if not isinstance(data["positions"], list) or any(
            set(x) != {f.name for f in fields(Position)} for x in data["positions"]
        ):
            raise ValueError("invalid position snapshot")
        data["positions"] = tuple(Position(**x) for x in data["positions"])
        return cls(**data)
