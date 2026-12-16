"""Execute accepted code and pinned public configuration in a fresh Python process."""

from __future__ import annotations

from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..infra.config import PROJECT_ROOT, load_settings, within_root
from ..infra.hashing import fingerprint, sha256
from ..infra.locking import exclusive_file_lock
from ..infra.publication import PublicationReader, write_object
from ..lab_implementation import source_files, source_record
from . import catalog

SOURCE_DIR = "models/research_sources_v2"
PACKAGES = ("pandas", "numpy", "duckdb", "scikit-learn", "lightgbm", "xgboost", "scipy")
# Only explicit public inputs are copied. Local accounts, secrets and workspace files are excluded.
PUBLIC = (
    "config/settings.example.toml",
    "config/research_sources_v1.json",
    "config/ml_complete_release_v9.json",
    "config/target_recovery_release_v1.json",
    "config/profit_pilot_v1.json",
    "config/profit_pilot_release_v1.json",
    "config/annual_recovery_release_v1.json",
    "config/market_formula_inputs_v1.json",
    "docs/research_reference_summary.json",
)
ENTRY = """import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()/'src'))
from quant_core.experiments.worker import run_pinned
run_pinned(sys.argv[1])
"""


def worker_environment(settings, workspace):
    env = dict(
        os.environ,
        PYTHONIOENCODING="utf-8",
        QUANT_WORKBENCH_DIR=str(workspace),
        QUANT_DATA_ROOT=str(settings.data_root),
        OPENBLAS_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
        OMP_NUM_THREADS="1",
    )
    if getattr(settings, "config_path", None):
        env["QUANT_CONFIG"] = str(settings.config_path)
    return env


def checked_bundle(settings, implementation):
    files = implementation["files_sha256"]
    digest = fingerprint(files)
    expected = f"{SOURCE_DIR}/{digest}"
    if (
        implementation.get("format") != 2
        or implementation["snapshot"] != expected
        or implementation["source_bundle_sha256"] != digest
        or not set(PUBLIC) <= files.keys()
        or "src/quant_core/experiments/worker.py" not in files
    ):
        raise ValueError("冻结源码包标识有误")
    folder = within_root(settings.warehouse, expected)
    if folder != settings.warehouse / expected or not folder.is_dir():
        raise ValueError("冻结源码包路径不可用")
    actual = {}
    for path in folder.rglob("*"):
        if path.is_symlink() or path.is_junction():
            raise ValueError("冻结源码中不允许链接")
        if path.is_file():
            actual[path.relative_to(folder).as_posix()] = sha256(path)
    if files != actual:
        raise ValueError("冻结源码内容与提交记录不符")
    return folder


def build_bundle(settings, root=PROJECT_ROOT):
    files = source_files(root) | {name: within_root(root, name) for name in PUBLIC}
    if any(path.resolve() != root / name for name, path in files.items()):
        raise ValueError("研究实现目录中不允许链接")
    hashes = {name: sha256(path) for name, path in files.items()}
    scope = ["src/quant_core", "scripts/research_lab.py", "scripts/_bootstrap.py", *PUBLIC]
    record = source_record(root, hashes, scope)
    digest = record["source_bundle_sha256"]
    record.update(format=2, snapshot=f"{SOURCE_DIR}/{digest}", scope="quant_core_and_lab_inputs")
    target = within_root(settings.warehouse, record["snapshot"])
    with exclusive_file_lock(target.with_suffix(".lock"), timeout=60):
        if not target.exists():
            with TemporaryDirectory(dir=target.parent) as temp:
                staging = Path(temp) / "bundle"
                for name, path in files.items():
                    dest = within_root(staging, name)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(path.read_bytes())
                    if sha256(dest) != hashes[name]:
                        raise ValueError("快照期间源码发生变化")
                os.rename(staging, target)
        checked_bundle(settings, record)
    return record


def environment():
    return {key: version(key) for key in PACKAGES}


def execute(settings, key, *, implementation=None, replay_of=None):
    from ..lab_store import LabStore, digest
    from ..lab_tasks import log_failure

    store = LabStore(settings)
    row = store.get(key)
    if row["state"] != "queued":
        return
    with exclusive_file_lock(store.workspace / "runs" / key / "dispatch.lock"):
        row = store.get(key)
        if row["state"] != "queued":
            return
        try:
            impl = implementation or build_bundle(settings)
            folder = checked_bundle(settings, impl)
            command = dict(
                key=key,
                implementation=impl,
                replay_of=replay_of,
                spec=digest(row["spec"]),
                inputs=digest(row["pins"]),
            )
            ref = write_object(settings, catalog.root(settings) / "dispatch", command)
            subprocess.run(
                [sys.executable, "-I", "-X", "utf8", "-B", "-u", "-c", ENTRY, json.dumps(ref)],
                check=True,
                cwd=folder,
                env=worker_environment(settings, store.workspace),
                stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if store.get(key)["state"] not in ("complete", "cancelled"):
                raise RuntimeError("冻结研究进程退出但未完成发布")
        except Exception as exc:
            if store.get(key)["state"] in ("queued", "running", "cancelling"):
                store.set_state(key, "failed", f"研究执行失败 · {type(exc).__name__}")
                log_failure(store, key, exc)
            raise


def run_pinned(reference):
    """Boot inside the verified bundle. Recheck the exact submission before claiming the queue."""
    from ..lab_store import LabStore, digest

    settings = load_settings()
    ref = json.loads(reference)
    doc = PublicationReader(settings).json(ref)
    if PROJECT_ROOT != checked_bundle(settings, doc["implementation"]):
        raise ValueError("当前运行的代码与登记源码目录不同")
    from ..lab_runner import run_frozen

    row = LabStore(settings).get(doc["key"])
    if doc["spec"] != digest(row["spec"]) or doc["inputs"] != digest(row["pins"]):
        raise ValueError("派发后实验参数或来源变化")
    run_frozen(settings, doc["key"], doc["implementation"], replay_of=doc["replay_of"])


def reproduce(settings, key):
    """Never rerun hash-only or unpinned legacy experiments using today's source."""
    from ..lab_store import LabStore

    original = catalog.load_lab(settings, key, deep=True)
    impl = original.get("implementation", {})
    if impl.get("format") != 2 or original.get("schema") != 2:
        raise ValueError("早期实验没有可执行的冻结环境，只能查阅已发布证据")
    if original["environment"] != environment() or original["python"] != platform.python_version():
        raise ValueError("重放需要与原实验相同的 Python 和依赖版本")
    store = LabStore(settings)
    run, _ = store._enqueue(original["spec"], uuid4().hex, original["sources"])
    execute(settings, run, implementation=impl, replay_of=key)
    result = catalog.load_lab(settings, run)
    return dict(id=run, original=key, equivalence=result["equivalence"])
