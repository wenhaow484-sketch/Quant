"""复核迁移前原件哈希，并按需只读检查现有小样本行情。"""

import argparse
import hashlib
import json
from pathlib import Path
import _bootstrap
from quant_core.config import load_settings, within_root
from quant_core.market import read_qmt_csv
from quant_core.quality import profile_daily
from quant_core.storage import inspect_database, read_parquet


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_manifest(path):
    baseline = json.loads(Path(path).read_text(encoding="utf-8"))
    problems = []
    for row in baseline["files"]:
        source = Path(row["path"])
        if not source.is_file():
            problems.append({"path": str(source), "problem": "missing"})
        elif sha256(source) != row["sha256"]:
            problems.append({"path": str(source), "problem": "content_changed"})
        elif source.stat().st_mtime_ns != int(row["mtime_ns"]):
            problems.append({"path": str(source), "problem": "mtime_changed"})
    return {"checked": len(baseline["files"]), "problems": problems}


def verify_copies(path, project_root):
    manifest = json.loads(Path(path).read_text(encoding="utf-8"))
    problems = []
    for row in manifest["copies"]:
        copy = within_root(Path(project_root), row["copy"])
        if not copy.is_file():
            problems.append({"path": str(copy), "problem": "missing"})
        elif sha256(copy) != row["sha256"]:
            problems.append({"path": str(copy), "problem": "content_changed"})
    return {"checked": len(manifest["copies"]), "problems": problems, "scope": "archived_original_copies"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--manifest", type=Path, default=_bootstrap.PROJECT_ROOT / "docs/audit/2026-10-24-source-manifest.json")
    parser.add_argument("--archived-copies", action="store_true", help="检查项目保存的原件副本；不要求旧桌面路径仍存在")
    parser.add_argument("--profile-market", action="store_true", help="逐个读取行情文件，未来数据变大后请先评估扫描成本")
    args = parser.parse_args()
    settings = load_settings(args.config)
    if args.archived_copies:
        integrity = verify_copies(_bootstrap.PROJECT_ROOT / "docs/audit/2026-10-24-copy-manifest.json", _bootstrap.PROJECT_ROOT)
    else:
        integrity = verify_manifest(args.manifest)
    result = {"integrity": integrity, "database": inspect_database(settings.database)}
    if args.profile_market:
        profiles = {}
        for source in sorted((settings.data_root / "raw/qmt").rglob("*.csv")):
            if source.name.startswith("universe_"):
                continue
            profiles[str(source.relative_to(settings.data_root))] = profile_daily(read_qmt_csv(source))
        for source in sorted(settings.legacy_daily.glob("*.parquet")):
            profiles[str(source.relative_to(settings.data_root))] = profile_daily(read_parquet(source))
        result["market"] = profiles
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["integrity"]["problems"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
