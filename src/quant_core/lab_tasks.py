"""Bounded local task logs and cooperative cancellation; no process killing."""

from datetime import datetime, timezone
from pathlib import Path
import traceback

from .config import within_root


class JobCancelled(Exception):
    """Cancellation requested in the local workspace."""


def log_path(store, key):
    store.get(key)  # Validates the run identifier, never accepts an arbitrary path.
    path = within_root(store.workspace, "runs/" + key + "/worker.log")
    if path.exists() and path.stat().st_nlink != 1:
        raise ValueError("任务日志路径异常")
    return path


def append_log(store, key, message):
    path = log_path(store, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    with path.open("a", encoding="utf8") as handle:
        handle.write(stamp + " " + message + "\n")


def log_failure(store, key, error):
    # 只记录异常类型、模块/函数/行号，不把异常参数、源码行或配置秘密写入日志。
    frames = traceback.extract_tb(error.__traceback__)
    details = "\n".join(f"  {Path(frame.filename).name}:{frame.lineno} in {frame.name}" for frame in frames)
    append_log(store, key, "FAILED " + type(error).__name__ + "\n" + details)


def read_log(store, key, limit=32768):
    if type(limit) is not int or not 1 <= limit <= 131072:
        raise ValueError("日志读取大小无效")
    path = log_path(store, key)
    if not path.exists():
        return ""
    with path.open("rb") as handle:
        handle.seek(max(0, path.stat().st_size - limit))
        return handle.read(limit).decode("utf8", errors="replace")


def request_cancel(store, key):
    store.get(key)
    with store.connection(True) as connection:
        changed = connection.execute(
            """UPDATE lab_runs SET state=CASE WHEN state='queued' THEN 'cancelled' ELSE 'cancelling' END,
               progress='已请求取消；在当前计算步骤结束后停止' WHERE id=? AND state IN ('queued','running')""", (key,)
        ).rowcount
    if changed:
        append_log(store, key, "CANCEL REQUESTED")
    return bool(changed)


def report_progress(store, key, message):
    with store.connection(True) as connection:
        changed = connection.execute(
            "UPDATE lab_runs SET progress=? WHERE id=? AND state='running'", (message[:500], key)
        ).rowcount
    if not changed:
        raise JobCancelled("任务已取消")
    append_log(store, key, message)
