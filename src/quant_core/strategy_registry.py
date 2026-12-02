"""多策略前瞻与影子账户注册表（单一事实源）。

统一管理「今日决策」工作区中所有已登记的策略实例，按状态区分为：
- `active`（运行中）：默认在「今日决策」主视图展示与监控；
- `paused`（已暂停）：历史只读记录折叠归档，不再作为默认活跃决策项；
- `archived`（历史归档）：仅保留可追溯证据。

后续新定型的短线或多因子策略只需在 `config/strategies_registry.json` 追加一条配置即可接入统一前瞻监控框架。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT

VALID_STRATEGY_STATUSES: tuple[str, ...] = ("active", "paused", "archived")
STATUS_LABELS: dict[str, str] = {
    "active": "运行中",
    "paused": "已暂停",
    "archived": "历史归档",
}
REGISTRY_PATH = PROJECT_ROOT / "config" / "strategies_registry.json"


@dataclass(frozen=True)
class StrategySpec:
    """单个前瞻/实盘跟踪策略的登记元信息。"""

    id: str
    name: str
    status: str
    view_kind: str
    category: str
    summary: str
    cadence: str = ""
    notes: str = ""

    def __post_init__(self) -> None:
        if self.status not in VALID_STRATEGY_STATUSES:
            raise ValueError(f"非法策略状态 {self.status!r}，必须为 {VALID_STRATEGY_STATUSES}")


DEFAULT_STRATEGIES: tuple[StrategySpec, ...] = (
    StrategySpec(
        id="low_amount_closing_v1",
        name="低成交金额 Top4（盘后选股与持仓对照）",
        status="active",
        view_kind="closing_picks",
        category="日频量价 · 盘后前瞻",
        summary="主板+创业板 / 沪深普通 A 股每日 20:30 封榜，跟踪前十排名、持仓跌出前四及昨日原榜报价表现。",
        cadence="每日 20:30 封榜",
        notes="历史回测存在极低流动性容量瓶颈，实盘参考须结合开盘竞价容量。",
    ),
    StrategySpec(
        id="forward_selection_v1",
        name="五因子前瞻与影子账户对照（XGBoost / Ridge / Hash）",
        status="paused",
        view_kind="forward_selection",
        category="月度/20日多因子 · 影子模拟",
        summary="2026-11-18 登记的 21 交易日三组对照纸面账本（策略未定型，已按要求暂停并只读留档）。",
        cadence="已暂停（保留只读档案）",
        notes="等待新短线或高逻辑策略定型后再另行登记正式前瞻。",
    ),
)


def load_strategies(path: Path | None = None) -> list[StrategySpec]:
    """加载策略注册表；若配置文件不存在则回退到内置默认登记。"""
    target = REGISTRY_PATH if path is None else path
    if not target.is_file():
        return list(DEFAULT_STRATEGIES)
    raw = json.loads(target.read_text(encoding="utf-8"))
    items = raw.get("strategies") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        raise ValueError("strategies_registry.json 缺少有效的 strategies 列表")
    specs: list[StrategySpec] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("策略登记条目必须为 JSON 对象")
        spec = StrategySpec(
            id=str(item["id"]),
            name=str(item["name"]),
            status=str(item["status"]),
            view_kind=str(item["view_kind"]),
            category=str(item.get("category", "")),
            summary=str(item.get("summary", "")),
            cadence=str(item.get("cadence", "")),
            notes=str(item.get("notes", "")),
        )
        if spec.id in seen:
            raise ValueError(f"策略登记存在重复 ID: {spec.id}")
        seen.add(spec.id)
        specs.append(spec)
    return specs


def partition_strategies(strategies: list[StrategySpec]) -> dict[str, list[StrategySpec]]:
    """按运行中 vs 已暂停/历史归档分组，方便「今日决策」首屏聚焦活跃策略。"""
    active = [s for s in strategies if s.status == "active"]
    inactive = [s for s in strategies if s.status != "active"]
    return {"active": active, "inactive": inactive}


def strategy_table_rows(strategies: list[StrategySpec]) -> list[dict[str, Any]]:
    """转换为工作台只读展示行。"""
    return [
        {
            "策略名称": s.name,
            "状态": STATUS_LABELS.get(s.status, s.status),
            "类型": s.category or "—",
            "更新节奏": s.cadence or "—",
            "说明": s.summary,
        }
        for s in strategies
    ]
