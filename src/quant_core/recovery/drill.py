"""Exercise current read paths in a new warehouse, never update the input catalog."""

from dataclasses import replace
from pathlib import Path
from shutil import copyfileobj

import pandas as pd

from .. import data_api as api, lhb_catalog
from ..datasets.lhb import monthly
from ..datasets.snapshots import DOMAINS, resolve_domain
from ..infra.config import within_root
from ..infra.publication import PublicationReader


def isolated(settings, output):
    root = Path(output).resolve()
    source = settings.data_root.resolve()
    if root.is_relative_to(source) or source.is_relative_to(root):
        raise ValueError("演练目录必须与真实数据目录完全分离")
    root.mkdir(parents=True, exist_ok=False)
    warehouse = root / settings.warehouse.name
    state = warehouse / "state"
    state.mkdir(parents=True, exist_ok=False)
    return replace(
        settings,
        data_root=root,
        warehouse=warehouse,
        state=state,
        raw=warehouse / "raw",
        core=warehouse / "core",
        mart=warehouse / "mart",
        reports=warehouse / "reports",
        catalog=warehouse / "catalog.duckdb",
    )


class _Copy:
    def __init__(self, settings, target):
        self.reader = PublicationReader(settings)
        self.target = PublicationReader(target)
        self.copied = {}

    def file(self, ref):
        source = self.reader.file(ref)
        dest = within_root(self.target.settings.warehouse, ref["path"])
        if dest not in self.copied:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with source.open("rb") as src, dest.open("xb") as out:
                copyfileobj(src, out, 1024 * 1024)
            self.copied[dest] = dest.stat().st_size
        return self.target.file(ref)

    def json(self, ref):
        self.file(ref)
        return self.target.json(ref)


def restore_lhb(settings, dest, copy, refs):
    """Recreate the selected bindings. Prior publication decisions remain in the original ledger."""
    selected = monthly(settings, refs)
    for month, release in selected.items():
        copy.file(refs[month])
        for ref in release["files"].values():
            copy.file(ref)
    lhb_catalog.register_many(dest, [(m, refs[m], doc) for m, doc in selected.items()])
    with lhb_catalog.portable_catalog(dest) as db:
        return {
            name: db.execute(f"select count(*) from {name}").fetchone()[0] for name in lhb_catalog.SCHEMAS
        }


def _same(left, right):
    pd.testing.assert_frame_equal(left, right, check_exact=True)
    if left.attrs != right.attrs:
        raise ValueError("迁移后数据来源或发布版本变化")
    return len(right)


def drill(settings, snapshot, output):
    """Copy the full frozen LHB month selection and representative files for the other domains."""
    pins = {key: resolve_domain(snapshot, key) for key in DOMAINS}
    dest = isolated(settings, output)
    copy = _Copy(settings, dest)
    result = dict(snapshot=snapshot["sha256"])
    result["lhb_totals"] = restore_lhb(settings, dest, copy, pins["lhb"])
    result["lhb_months"] = len(pins["lhb"])
    before = api.read_lhb(settings, symbol="002086.SZ", snapshot=snapshot)
    after = api.read_lhb(dest, symbol="002086.SZ")
    result["lhb_query"] = {key: _same(frame, after[key]) for key, frame in before.items()}

    def sample(key, read, **kwargs):
        before = read(settings, snapshot=snapshot, **kwargs)
        after = read(dest, snapshot=snapshot, **kwargs)
        result[key] = dict(rows=_same(before, after), query=kwargs)
        if before.empty:
            raise ValueError(f"空样本不能验证搬迁 {key}")

    close = copy.json(pins["daily"]["closing"])
    day = close["as_of"]
    copy.file(close["days"][day]["data"])
    sample("daily", api.read_closing_day, day=day)

    releases = pins["minute_bars"]["base"]
    day = max(releases)
    copy.file(copy.json(releases[day]["ref"])["files"]["plain"])
    sample("minute_bars", api.read_minute, day_from=day, day_to=day, symbol="000001.SZ")

    day = max(pins["opening_auction"])
    auction = pins["opening_auction"][day]
    copy.file(copy.json(auction["ref"])["data"])
    if auction.get("screen_ref"):
        copy.file(copy.json(auction["screen_ref"])["data"])
    sample("opening_auction", api.read_auction, day_from=day, day_to=day, verified_only=False)

    financial = pins["financial_pit"]
    canonical = copy.json(financial["canonical"])
    copy.file(copy.json(financial["upstream"])["outputs"]["months"])
    month = max(canonical["months"])
    copy.file(canonical["months"][month]["data"])
    sample("financial_pit", api.read_financial, month=month)

    directory = max(
        (r for r in pins["ths_indices"]["partitions"] if r["domain"] == "directory"),
        key=lambda r: (r["last_date"], r["fetched_at"]),
    )
    copy.file(dict(path=directory["path"], sha256=directory["digest"]))
    day = directory["last_date"]
    index = api.read_ths_index_directory(dest, day, snapshot=snapshot)
    if not index or index != api.read_ths_index_directory(settings, day, snapshot=snapshot):
        raise ValueError("迁移后指数目录不一致")
    result["ths_indices"] = dict(rows=len(index), query=dict(day=day))
    api.save_snapshot(snapshot, dest.data_root / "snapshot.json")
    return result | dict(verified_files=len(copy.copied), bytes=sum(copy.copied.values()))
