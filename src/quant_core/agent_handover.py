"""主 Agent 任次与仓库交接表。只管理协作状态，不启动业务任务。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
import json
from pathlib import Path
import re

from .infra.artifacts import json_new, utc_now
from .infra.hashing import fingerprint


@dataclass(frozen=True)
class Term:
    number: int = 0
    owner: str | None = None
    since: str = ""


def read_term(directory: Path) -> Term:
    """任次文件按序追加，缺号或损坏时不能当成无人负责。"""
    if not directory.exists():
        return Term()
    records = sorted(p for p in directory.iterdir() if p.name.startswith("lead-"))
    if not records:
        return Term()
    for index, path in enumerate(records, 1):
        if path.name != f"lead-{index:08d}.json":
            raise ValueError("主 Agent 任次文件不连续，请保留现场核查")
    data = json.loads(records[-1].read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or set(data) != {"number", "owner", "since"}
        or type(data["number"]) is not int
        or data["number"] != len(records)
        or not isinstance(data["since"], str)
        or datetime.fromisoformat(data["since"]).tzinfo is None
        or (
            data["owner"] is not None
            and (not isinstance(data["owner"], str) or not re.fullmatch(r"[0-9a-f]{64}", data["owner"]))
        )
    ):
        raise ValueError("主 Agent 任次记录损坏，请保留现场核查")
    return Term(**data)


def session_owner(thread: str | None) -> str | None:
    return fingerprint(thread) if thread and thread.strip() else None


def coordinate(directory: Path, action: str, expected: int, thread: str | None) -> Term:
    """同一任次的两个并发申请只能有一个排他发布成功。"""
    if action not in {"takeover", "release", "check"}:
        raise ValueError("未知操作")
    owner = session_owner(thread)
    if not owner:
        raise ValueError("缺少 CODEX_THREAD_ID，只能查看状态")
    current = read_term(directory)
    if expected != current.number:
        raise ValueError("任次已改变，请重新核对，勿自动重试")
    if action != "takeover" and owner != current.owner:
        raise ValueError("本会话未在任，停止派活和写入")
    if action == "check" or (action == "takeover" and owner == current.owner):
        return current
    following = Term(expected + 1, None if action == "release" else owner, utc_now())
    try:
        json_new(directory / f"lead-{following.number:08d}.json", asdict(following))
    except FileExistsError:
        raise ValueError("其他会话已先完成交接，请重新核对，勿自动重试") from None
    return following


def _rows(path: Path, headers: tuple[str, ...]):
    """只接受一张连续表，缺表头、漏分隔行或断行时拒绝漏报在途任务。"""
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
    indexes = [i for i, line in enumerate(lines) if "|" in line or re.match(r"Q-[0-9]", line)]
    if len(indexes) < 2:
        raise ValueError(f"{path.name} 缺少交接表")
    for offset, i in enumerate(indexes):
        line = lines[i]
        row = [field.strip() for field in line[1:-1].split("|")]
        if (
            i != indexes[0] + offset
            or not line.startswith("|")
            or not line.endswith("|")
            or len(row) != 6
            or not all(row)
        ):
            raise ValueError(f"{path.name} 第 {i + 1} 行需要连续表格和六个非空栏位")
        if offset == 0:
            if tuple(row[: len(headers)]) != headers:
                raise ValueError(f"{path.name} 表头不匹配")
        elif offset == 1:
            if not all(re.fullmatch(r":?-{3,}:?", field) for field in row):
                raise ValueError(f"{path.name} 缺少表头分隔行")
        elif not re.fullmatch(r"Q-[0-9]{3,}", row[0]):
            raise ValueError(f"{path.name} 第 {i + 1} 行任务编号无效")
        else:
            yield row


def pending_tasks(docs: Path) -> list[str]:
    """保留暂停和受阻项目。不能只改任务状态就宣告通过。"""
    states = {"待分派", "进行中", "待验收", "返工", "受阻", "暂停", "已验收", "已取消"}
    tasks: dict[str, list[str]] = {}
    for row in _rows(docs / "TASKS.md", ("编号", "状态")):
        key, state = row[:2]
        if key in tasks or state not in states:
            raise ValueError(f"{key} 任务编号重复或状态未知")
        tasks[key] = row
    latest = {}
    for key, day, result, *_ in _rows(docs / "ACCEPTANCE.md", ("编号", "日期", "结论")):
        date.fromisoformat(day)
        if key not in tasks or result not in {"通过", "退回", "受阻", "取消"}:
            raise ValueError(f"{key} 缺少任务或验收结论未知")
        latest[key] = result
    pending = []
    for key, row in tasks.items():
        required = {"已验收": "通过", "已取消": "取消"}.get(row[1])
        if required and latest.get(key) != required:
            raise ValueError(f"{key} 已关闭但没有匹配的最终验收记录")
        if not required:
            pending.append(" · ".join(row))
    return pending
