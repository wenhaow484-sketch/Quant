"""Verify all selected query inputs independently of the live catalogs and derived caches."""

from ..infra.config import load_settings
from ..infra.publication import PublicationReader
from . import snapshots
from .lhb import monthly
from .minute import partition_manifest


def _daily(reader, pins):
    market = reader.json(pins["market"]) if pins["market"] else None
    if market:
        if market["kind"] != "market_factor_history_v1":
            raise ValueError("历史日线清单类型不一致")
        for month, item in market["months"].items():
            if month != item["period"]:
                raise ValueError("历史日线月份不一致")
            reader.file(item["data"])
            reader.file(item["inputs"])
    if pins["closing"]:
        close = reader.json(pins["closing"])
        if (
            close["kind"] != "closing_update_v1"
            or close["baseline"] != pins["market"]
            or close["dates"] != sorted(close["days"])
        ):
            raise ValueError("盘后日线登记与历史锚点不一致")
        for item in close["days"].values():
            reader.file(item["data"])
            reader.file(item["source"])
    for item in pins["monthly"].values():
        reader.file(item["data"])
    snapshots._calendar(reader.settings, pins)


def _minutes(reader, pins):
    for group, parts in pins.items():
        if group not in ("base", "post_derived"):
            raise ValueError("未知分钟数据域")
        for day, part in parts.items():
            doc = partition_manifest(reader, dict(day=day, **part))
            if group == "post_derived" and doc["inputs"]["source"] != pins["base"][day]["ref"]:
                raise ValueError("分钟派生版本来源不一致")
            for table in ("plain", "post", "coverage") if group == "base" else ("post_derived",):
                reader.file(doc["files"][table])


def _auctions(reader, pins):
    screens = {}
    for day, item in pins.items():
        doc = reader.json(item["ref"])
        if (
            doc["trade_date"] != day
            or doc["version"] != item["version"]
            or doc["kind"] != "stock_opening_auction_v1"
            or int(doc["expected"]) != int(item["expected"])
        ):
            raise ValueError("竞价登记与清单不一致")
        reader.file(doc["data"])
        screen = item.get("screen_ref")
        if screen:
            screens[(screen["path"], screen["sha256"])] = screen
    if len(screens) > 1:
        raise ValueError("补充报价版本不唯一")
    for ref in screens.values():
        reader.file(reader.json(ref)["data"])


def _lhb(reader, pins):
    for month in monthly(reader.settings, pins).values():
        for key in ("lhb_events", "lhb_seats", "lhb_coverage"):
            reader.file(month["files"][key])
    for ref in pins.values():
        reader.file(ref)


def _financial(reader, pins):
    from ..financial_canonical import KIND, validate_upstream

    doc = reader.json(pins["canonical"])
    index = reader.json(reader.json(pins["upstream"])["outputs"]["months"])
    if doc["kind"] != KIND or not doc["months"] or doc["months"].keys() != index.keys():
        raise ValueError("财务快照未覆盖上游全部月份")
    validate_upstream(doc, pins["upstream"], index)
    for month, item in doc["months"].items():
        reader.file(item["data"])
        reader.file(index[month])


def _indices(reader, pins):
    for item in pins["partitions"]:
        reader.file(dict(path=item["path"], sha256=item["digest"]))


def verify_snapshot(snapshot, settings=None):
    """Hash every direct input. This is independent of row-level quality and economic admissibility."""
    settings = settings or load_settings()
    selections = snapshots._validate(snapshot)["datasets"]
    checks = dict(
        daily=_daily,
        minute_bars=_minutes,
        opening_auction=_auctions,
        lhb=_lhb,
        financial_pit=_financial,
        ths_indices=_indices,
    )
    counts = {}
    sizes = {}
    for name, pins in selections.items():
        reader = PublicationReader(settings)
        checks[name](reader, pins)
        if not reader.inputs:
            raise ValueError(f"快照域为空 {name}")
        sizes.update({path: path.stat().st_size for path in reader.inputs})
        counts[name] = len(reader.inputs)
    return dict(sha256=snapshot["sha256"], domains=counts, files=len(sizes), bytes=sum(sizes.values()))
