"""只读核验旧备份，并在独立临时副本验证恢复；不清理任何历史文件。"""
import hashlib
import json
from pathlib import Path
import re
import shutil
import os
import subprocess
import uuid

import duckdb


class BackupVerificationError(RuntimeError):
    """只携带安全的错误类别，避免回显旧配置或供应商内容。"""


def _digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def _inside(root, relative):
    part = Path(relative)
    if part.is_absolute() or part.drive or ".." in part.parts:
        raise BackupVerificationError("manifest_path_escape")
    target = root.joinpath(part)
    current = target
    while current != root:
        if current.is_symlink() or current.is_junction():
            raise BackupVerificationError("backup_link_rejected")
        current = current.parent
    target = target.resolve()
    if not target.is_relative_to(root):
        raise BackupVerificationError("manifest_path_escape")
    return target


def _quoted(value):
    return '"' + value.replace('"', '""') + '"'


def _git(arguments, cwd):
    process = subprocess.run(["git", *arguments], env=dict(os.environ), cwd=cwd, capture_output=True, check=False)
    if process.returncode:
        raise BackupVerificationError("git_bundle_verification_failed")
    return process


def verify_backup(manifest_path, scratch_root):
    """验证 project/data 全部文件、Parquet、独立恢复库及 Git bundle。

    manifest 是本项目安全备份程序生成的本地清单。仅恢复副本可以写入；
    scratch_root 必须位于备份和原数据目录之外。失败也保留临时证据，
    不自动删除旧目录、备份或恢复副本。
    """
    manifest_path = Path(manifest_path).resolve(strict=True)
    backup = manifest_path.parent
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    scratch = Path(scratch_root).resolve()
    data_root = Path(manifest["data_root"]).resolve()
    if scratch.is_relative_to(backup) or scratch.is_relative_to(data_root):
        raise BackupVerificationError("scratch_overlaps_protected_root")
    database_relative = Path(manifest["database"]).resolve().relative_to(data_root)
    protected_db = _inside((backup / "data").resolve(), database_relative)
    totals = {}
    for category in ("project", "data"):
        root = (backup / category).resolve(strict=True)
        total_bytes = 0
        for relative, expected in manifest[category].items():
            path = _inside(root, relative)
            if (not path.is_file() or path.stat().st_size != expected["bytes"]
                    or _digest(path) != expected["sha256"]):
                raise BackupVerificationError("backup_file_hash_mismatch")
            total_bytes += expected["bytes"]
        totals[category] = {"files": len(manifest[category]), "bytes": total_bytes}
    if not protected_db.is_file():
        raise BackupVerificationError("backup_database_missing")

    # 仅新建 UUID 目录，不复用已有恢复文件，也不在旧数据库上执行 DDL。
    scratch.mkdir(parents=True, exist_ok=True)
    restore = scratch / ("legacy-restore-" + uuid.uuid4().hex)
    restore.mkdir(exist_ok=False)
    restored_db = restore / "restored.duckdb"
    shutil.copy2(protected_db, restored_db)
    counts = {}
    from .infra.database import catalog_connection
    with catalog_connection(restored_db, read_only=False) as connection:
        for schema, name, sql in manifest["views"]:
            # 原 SQL 仅来自备份的视图定义；禁止多语句及其他数据库对象语句。
            statements = connection.extract_statements(sql)
            if len(statements) != 1 or not re.match(r"^CREATE\s+VIEW\b", sql, re.I):
                raise BackupVerificationError("unsupported_backup_view")
            fixed = sql.replace(data_root.as_posix(), (backup / "data").as_posix())
            fixed = fixed.replace(str(data_root), str(backup / "data"))
            fixed = re.sub(r"^CREATE\s+VIEW\b", "CREATE OR REPLACE VIEW", fixed, count=1, flags=re.I)
            connection.execute(fixed)
        for schema, name, _ in manifest["tables"] + manifest["views"]:
            counts[schema + "." + name] = connection.execute(
                "SELECT count(*) FROM " + _quoted(schema) + "." + _quoted(name)).fetchone()[0]
    if counts != manifest["counts"]:
        raise BackupVerificationError("restored_object_counts_mismatch")

    parquet_checks = []
    expected_parquet = {item["path"]: item["rows"] for item in manifest.get("parquet_checks", [])}
    with duckdb.connect() as connection:
        for relative in sorted(manifest["data"]):
            if relative.lower().endswith(".parquet"):
                rows = connection.execute("SELECT count(*) FROM read_parquet(?)", [
                    str(_inside((backup / "data").resolve(), relative))]).fetchone()[0]
                if relative in expected_parquet and rows != expected_parquet[relative]:
                    raise BackupVerificationError("backup_parquet_count_mismatch")
                parquet_checks.append({"path": relative, "rows": rows})

    # 在空临时 Git 仓库验证 bundle 前提并实际导入对象；不碰活动仓库的引用。
    git_restore = restore / "git"
    git_restore.mkdir()
    _git(["init", "--quiet"], git_restore)
    bundle = _inside(backup, "history.bundle")
    _git(["bundle", "verify", str(bundle)], git_restore)
    _git(["fetch", "--quiet", str(bundle), "+refs/*:refs/restored/*"], git_restore)
    _git(["fsck", "--full", "--strict"], git_restore)
    # 副本恢复之后再次确认备份原件没有被 DuckDB 或其他代码修改。
    expected_db = manifest["data"][database_relative.as_posix()]["sha256"]
    if _digest(protected_db) != expected_db:
        raise BackupVerificationError("backup_database_changed")
    return {"status": "PASS", "backup": str(backup), "verified": totals,
            "restored_counts": counts, "parquet_checks": parquet_checks,
            "bundle_verified": True, "bundle_objects_restored": True,
            "restore_directory": str(restore), "permanent_deletions": 0}
