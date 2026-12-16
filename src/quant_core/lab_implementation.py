"""Copy actual research source, including indirect imports, into each new run."""

import hashlib
import json
from pathlib import Path
import os
import subprocess

from .config import PROJECT_ROOT
from .infra.hashing import sha256


def source_files(root):
    paths = list((root / "src/quant_core").rglob("*.py"))
    paths += [root / "scripts/research_lab.py", root / "scripts/_bootstrap.py"]
    catalog = root / "config/market_formula_inputs_v1.json"
    if catalog.is_file():
        paths.append(catalog)
    return {path.relative_to(root).as_posix(): path for path in sorted(paths)}


def source_record(root, hashes, scope):
    def git(*args):
        return subprocess.run(["git", *args], env=dict(os.environ), cwd=root, check=True, capture_output=True).stdout

    return dict(
        git_commit=git("rev-parse", "HEAD").decode().strip(),
        dirty=bool(git("status", "--porcelain", "--", *scope).strip()),
        git_diff_sha256=hashlib.sha256(git("diff", "HEAD", "--binary", "--", *scope)).hexdigest(),
        files_sha256=hashes,
        source_bundle_sha256=hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest(),
        snapshot="implementation",
        scope="entire_quant_core_package_and_worker_entrypoints",
    )


def capture_source(folder, root=PROJECT_ROOT):
    root = Path(root)
    files = source_files(root)
    hashes = {name: sha256(path) for name, path in files.items()}
    scope = ["src/quant_core", "scripts/research_lab.py", "scripts/_bootstrap.py", "config/market_formula_inputs_v1.json"]

    record = source_record(root, hashes, scope)
    for name, path in files.items():
        target = folder / record["snapshot"] / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as handle:
            handle.write(path.read_bytes())
        if sha256(target) != hashes[name]:
            raise ValueError("源码在快照期间发生变化")
    return record


def confirm_source(record, root=PROJECT_ROOT):
    actual = {name: sha256(path) for name, path in source_files(Path(root)).items()}
    if actual != record["files_sha256"]:
        raise ValueError("运行期间研究实现发生变化，请复制配置重试")
