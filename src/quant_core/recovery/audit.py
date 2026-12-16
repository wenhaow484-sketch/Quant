"""Read only metadata for each catalog. A duplicate digest never implies deletion permission."""

from collections import defaultdict
from pathlib import Path
import os
import re

from ..catalog_registry import DOMAIN_DBS
from ..infra.database import READ_DUCKDB_CONFIG, catalog_connection
from ..infra.hashing import sha256


def _group(relative):
    if relative == "catalog.duckdb":
        return "sample"
    if relative.removeprefix("state/") in DOMAIN_DBS.values():
        return "active"
    for prefix, group in (
        ("market_", "monthly_market"),
        ("cross_month_", "cross_month"),
        ("early_window_bridges/", "early_bridges"),
        ("history_", "schedulers"),
    ):
        if relative.startswith("state/" + prefix):
            return group
    return "other_campaigns"


def _inspect(path):
    # Do not bind historical views. Their SQL may still refer to an old drive.
    with catalog_connection(path, read_only=True, config=READ_DUCKDB_CONFIG) as db:
        tables = db.execute("""select schema_name,table_name from duckdb_tables()
                              where not internal order by 1,2""").fetchall()
        counts = {}
        for schema, name in tables:
            quoted = ".".join('"' + value.replace('"', '""') + '"' for value in (schema, name))
            key = name if schema == "main" else f"{schema}.{name}"
            counts[key] = db.execute(f"select count(*) from {quoted}").fetchone()[0]
        views = db.execute("select sql from duckdb_views() where not internal").fetchall()
        absolute = sum(bool(re.search(r"[a-zA-Z]:[\\/]", sql or "")) for (sql,) in views)
        return dict(tables=counts, views=len(views), absolute_views=absolute)


def inventory(settings):
    """Tag original records separately from regenerable SQL projections, even in the same DB."""
    files = sorted(settings.state.rglob("*.duckdb"))
    if settings.catalog.is_file():
        files.insert(0, settings.catalog)
    totals: defaultdict[str, dict[str, int]] = defaultdict(
        lambda: dict(files=0, bytes=0, views=0, absolute_views=0, unreadable=0)
    )
    records = []
    for path in files:
        relative = path.relative_to(settings.warehouse).as_posix()
        group = _group(relative)
        row = dict(path=relative, group=group, bytes=path.stat().st_size)
        try:
            if not path.resolve().is_relative_to(settings.warehouse.resolve()):
                raise ValueError("catalog_outside_warehouse")
            row.update(_inspect(path))
            row["retention"] = {
                "active": "operational",
                "sample": "sample_only",
                "cross_month": "preserve_publication_history",
            }.get(group) or (
                "preserve_ledger"
                if group in ("monthly_market", "early_bridges", "schedulers")
                or any(re.search(r"receipt|request|api_attempt|raw_batch|budget", k) for k in row["tables"])
                else "audit_only"
            )
        except Exception as exc:
            row.update(retention="preserve_unverified", unreadable=1, error=type(exc).__name__)
        totals[group]["files"] += 1
        for key in ("bytes", "views", "absolute_views", "unreadable"):
            totals[group][key] += row.get(key, 0)
        records.append(row)
    return dict(catalogs=len(files), groups=dict(totals), records=records)


def _regular_files(root):
    def fail(error):
        raise error

    for folder, dirs, files in os.walk(root, onerror=fail):
        base = Path(folder)
        dirs[:] = [
            name for name in dirs if not (base / name).is_symlink() and not (base / name).is_junction()
        ]
        for name in files:
            path = base / name
            if not path.is_symlink() and path.suffix.lower() == ".parquet":
                yield path


def duplicate_inventory(settings):
    """Group equal-size candidates, count each inode once, then compare full SHA-256."""
    candidates: defaultdict[int, dict[tuple[int, int] | str, tuple[Path, os.stat_result]]] = defaultdict(dict)
    files = size = hashed = physical = 0
    for root in (settings.core, settings.mart, settings.warehouse / "models"):
        if not root.is_dir() or root.is_symlink() or root.is_junction():
            continue
        if not root.resolve().is_relative_to(settings.warehouse.resolve()):
            raise ValueError("directory_outside_warehouse")
        for path in _regular_files(root):
            st = path.stat()
            files += 1
            size += st.st_size
            key = (st.st_dev, st.st_ino) if st.st_ino else str(path)
            candidates[st.st_size].setdefault(key, (path, st))
    matches = []
    for length, by_inode in sorted(candidates.items(), reverse=True):
        physical += len(by_inode)
        if len(by_inode) < 2 or length == 0:
            continue
        by_digest = defaultdict(list)
        for path, old in by_inode.values():
            digest = sha256(path)
            new = path.stat()
            if any(
                getattr(old, k) != getattr(new, k)
                for k in ("st_size", "st_ino", "st_dev", "st_mtime_ns", "st_ctime_ns", "st_nlink")
            ):
                raise ValueError("file_changed_during_audit")
            hashed += length
            by_digest[digest].append(
                dict(path=path.relative_to(settings.warehouse).as_posix(), links=new.st_nlink)
            )
        for digest, members in by_digest.items():
            if len(members) > 1:
                matches.append(
                    dict(sha256=digest, bytes=length, extra_bytes=length * (len(members) - 1), files=members)
                )
    return dict(
        files=files,
        logical_bytes=size,
        distinct_files=physical,
        hashed_bytes=hashed,
        duplicate_groups=len(matches),
        extra_logical_bytes=sum(g["extra_bytes"] for g in matches),
        groups=matches,
    )
