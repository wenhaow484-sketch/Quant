"""Display groups, after-close automation and research admission are independent."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT

VALID_STRATEGY_STATUSES: tuple[str, ...] = ("active", "paused", "archived")
STATUS_LABELS: dict[str, str] = {
    "active": "跟踪中",
    "paused": "已暂停",
    "archived": "历史归档",
}
ADMISSION_LABELS = {"observation": "仅供研究观察", "historical": "历史留档", "blocked": "暂停使用"}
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
    auto_run: bool = False
    admission: str = "historical"

    def __post_init__(self) -> None:
        if not self.id.strip() or not self.name.strip() or type(self.auto_run) is not bool:
            raise ValueError("策略编号、名称或自动运行设置无效")
        if self.admission not in ("observation", "historical", "blocked"):
            raise ValueError("策略研究准入状态无效")
        if self.auto_run and (
            self.id != "low_amount_closing_v1"
            or self.view_kind != "closing_picks"
            or self.status != "active"
            or self.admission != "observation"
        ):
            raise ValueError("仅允许已登记且处于观察中的盘后榜单自动运行")
        if self.status not in VALID_STRATEGY_STATUSES:
            raise ValueError(f"非法策略状态 {self.status!r}，必须为 {VALID_STRATEGY_STATUSES}")


def load_strategies(path: Path | None = None) -> list[StrategySpec]:
    """缺少配置或使用旧版配置均不默认启动任何任务。"""
    target = REGISTRY_PATH if path is None else path
    if not target.is_file():
        raise FileNotFoundError("策略配置缺失，自动运行已停用")
    raw = json.loads(target.read_text(encoding="utf-8"))
    items = raw.get("strategies") if isinstance(raw, dict) else None
    if isinstance(raw, dict) and raw.get("kind", "strategy_registry_v1") not in (
        "strategy_registry_v1",
        "strategy_registry_v2",
    ):
        raise ValueError("策略登记版本无效")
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
            auto_run=item.get("auto_run", False) if raw.get("kind") == "strategy_registry_v2" else False,
            admission=item.get("admission", "historical"),
        )
        if spec.id in seen:
            raise ValueError(f"策略登记存在重复 ID: {spec.id}")
        seen.add(spec.id)
        specs.append(spec)
    return specs


def closing_automation() -> bool:
    return any(spec.auto_run and spec.id == "low_amount_closing_v1" for spec in load_strategies())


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
            "自动排名": "已开启" if s.auto_run else "已关闭",
            "研究准入": ADMISSION_LABELS[s.admission],
            "类型": s.category or "—",
            "更新节奏": s.cadence or "—",
            "说明": s.summary,
        }
        for s in strategies
    ]
