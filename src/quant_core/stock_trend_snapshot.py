"""Read-only, integrity-checked research snapshot for the workbench."""

import hashlib
import json
from pathlib import Path

from .config import workbench_dir


def trend_snapshot_digest(value: dict) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def trend_snapshot_path() -> Path:
    return workbench_dir() / "research_snapshots" / "stock_trends.json"


def iteration_snapshot_path() -> Path:
    return workbench_dir() / "research_snapshots" / "stock_iterations.json"


def moving_average_snapshot_path() -> Path:
    return workbench_dir() / "research_snapshots" / "stock_moving_averages.json"


def _read(file: Path) -> dict | None:
    if not file.is_file():
        return None
    payload = json.loads(file.read_text(encoding="utf-8"))
    data = payload["data"]
    if data["format"] != 1 or trend_snapshot_digest(data) != payload["sha256"]:
        raise ValueError("股票趋势研究摘要的校验值不一致")
    return data


def read_stock_trend_snapshot() -> dict | None:
    return _read(trend_snapshot_path())


def read_iteration_snapshot() -> dict | None:
    return _read(iteration_snapshot_path())


def read_moving_average_snapshot() -> dict | None:
    return _read(moving_average_snapshot_path())
