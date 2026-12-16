"""Private local persistence and a validated, inert draft format."""
from contextlib import contextmanager
from datetime import date
import json
import math
from pathlib import Path
import sqlite3
from uuid import uuid4


KINDS = {"note", "view", "draft"}


class Workspace:
    def __init__(self, project, data_root, folder=".quant-workbench"):
        base = Path(project).resolve()
        directory = base / folder
        data_root = Path(data_root).resolve()
        if (directory.resolve() != directory or not directory.is_relative_to(base)
                or directory.is_relative_to(data_root) or data_root.is_relative_to(directory)):
            raise ValueError("用户工作区必须独立于数据根")
        self.path = directory / "workspace.sqlite3"
        if self.path.resolve() != self.path:
            raise ValueError("用户工作区文件路径异常")

    @contextmanager
    def connection(self):
        self.path.parent.mkdir(exist_ok=True)
        if self.path.resolve() != self.path or (self.path.exists() and self.path.stat().st_nlink != 1):
            raise ValueError("用户工作区文件路径异常")
        con = sqlite3.connect(self.path, timeout=5)
        try:
            with con:
                con.execute("""CREATE TABLE IF NOT EXISTS records (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
                    payload TEXT NOT NULL, updated TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
                yield con
        finally:
            con.close()

    def list(self, kind):
        with self.connection() as con:
            rows = con.execute(
                "SELECT id,name,payload,updated FROM records WHERE kind=? ORDER BY updated DESC,id",
                (kind,)).fetchall()
        return [{"id": key, "name": name, "payload": json.loads(body), "updated": updated}
                for key, name, body, updated in rows]

    def save(self, kind, name, payload, record_id=None):
        name = name.strip()
        if kind not in KINDS or not 1 <= len(name) <= 100:
            raise ValueError("请提供 1 至 100 字的记录名称")
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        if len(encoded) > 20000:
            raise ValueError("研究记录过长")
        with self.connection() as con:
            if record_id is None:
                record_id = uuid4().hex
                con.execute("INSERT INTO records(id,kind,name,payload) VALUES (?,?,?,?)",
                            (record_id, kind, name, encoded))
            elif con.execute("""UPDATE records SET name=?,payload=?,updated=CURRENT_TIMESTAMP
                WHERE id=? AND kind=?""", (name, encoded, record_id, kind)).rowcount != 1:
                raise ValueError("记录已不存在")
        return record_id

    def delete(self, kind, record_id):
        with self.connection() as con:
            con.execute("DELETE FROM records WHERE id=? AND kind=?", (record_id, kind))


def validate_draft(draft, research):
    if draft["versions"] != research.provenance:
        raise ValueError("草稿引用与所选发布版本不一致")
    if draft["strategy"] not in (research.review or {}).get("backtest", {}):
        raise ValueError("策略引用不可用")
    for name, low, high in (("top_n", 1, 1000), ("hold_days", 1, 252), ("phase", 0, 20)):
        value = draft[name]
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"参数超出范围 · {name}")
    for name, high in (("commission", 0.1), ("minimum", 1000), ("stamp", 0.1),
                       ("slippage", 0.1), ("liquidity", 1), ("limit_buffer", 0.2)):
        value = draft[name]
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= high:
            raise ValueError(f"假设超出范围 · {name}")
    start, end = (date.fromisoformat(draft[key]) for key in ("start", "end"))
    if not research.start <= start <= end <= research.end:
        raise ValueError("草稿区间超出数据覆盖")
    if not isinstance(draft["hypothesis"], str) or len(draft["hypothesis"]) > 4000:
        raise ValueError("研究假设格式无效")
    return draft
