"""Backend for opt-in single-factor jobs and immutable comparison lookups."""

import os
from pathlib import Path
import subprocess

from .config import PROJECT_ROOT, workbench_dir
from .factor_mining import read_status, state_dir
from .lab_store import active_process
from .infra.locking import exclusive_file_lock
from .market_formula_store import _read, _replace


def launch(settings, horizons, operation):
    if (
        operation not in {"run", "compare"}
        or not horizons
        or any(type(h) is not int or h <= 0 for h in horizons)
    ):
        raise ValueError("无效的研究操作或期限")
    directory = state_dir(settings)
    path = directory / "ui_worker.json"
    with exclusive_file_lock(directory / "launch.lock", timeout=3):
        if path.is_file() and active_process(_read(path).get("pid")):
            return
        state = read_status(settings)
        if operation == "run" and state.get("state") == "running" and active_process(state.get("pid")):
            return
        env = PROJECT_ROOT / ".tmp" / "research-lab-venv"
        python = Path(
            os.environ.get(
                "QUANT_LAB_PYTHON", env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            )
        )
        if not python.is_file():
            raise ValueError("请配置 QUANT_LAB_PYTHON 研究解释器")
        log = workbench_dir(PROJECT_ROOT) / "mining" / "worker.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as out:
            proc = subprocess.Popen(
                [
                    str(python),
                    "-u",
                    "-B",
                    str(PROJECT_ROOT / "scripts/factor_mining.py"),
                    operation,
                    "--write",
                    "--horizons",
                    *[str(h) for h in horizons],
                ],
                cwd=PROJECT_ROOT,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                start_new_session=os.name != "nt",
                env=os.environ
                | {
                    "QUANT_DATA_ROOT": str(settings.data_root),
                    "QUANT_CONFIG": str(settings.config_path),
                    "PYTHONIOENCODING": "utf-8",
                },
            )
        _replace(path, dict(pid=proc.pid, operation=operation, horizons=horizons))


def published_comparison(settings, reader, rec, ref):
    path = settings.reports / "factor_mining_v1" / rec["study"] / "comparison.json"
    relative = path.relative_to(settings.warehouse).as_posix()
    pin = None
    # A dated research release keeps the pairing after the worker advances its current pointer.
    for registration in sorted((PROJECT_ROOT / "research" / "factors").glob("factor_mining_release_*.json")):
        registered = _read(registration)
        if registered.get("admission") != ref or not registered.get("comparison"):
            continue
        candidate = registered["comparison"]
        if candidate["path"] != relative or (pin and pin != candidate):
            raise ValueError("同版扣费对照的登记凭据不一致")
        pin = candidate
    if pin is None:
        pointer = state_dir(settings) / "comparison.json"
        current = _read(pointer) if pointer.is_file() else None
        if current and current["path"] == relative:
            pin = current
    if pin is None:
        if path.is_file():
            raise ValueError("此版本有对照文件，缺少与之绑定的发布哈希")
        return {}
    compared = reader.json(pin)
    if compared["kind"] != "factor_mining_comparison_v1" or compared["source"] != ref:
        raise ValueError("扣费对照来源与所选准入版本不匹配")
    return compared


def comparison_progress(settings, rec):
    receipt = settings.reports / "factor_mining_v1" / rec["study"] / "comparison_progress.json"
    return _read(receipt) if receipt.is_file() else {}
