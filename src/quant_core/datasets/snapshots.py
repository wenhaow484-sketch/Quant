"""Cross-domain immutable selection. Contains references and calendar dates, never market rows."""

from __future__ import annotations

import json
from pathlib import Path

from ..infra.artifacts import json_new
from ..infra.config import load_settings
from ..infra.hashing import fingerprint
from ..infra.publication import PublicationReader

DOMAINS = ("daily", "opening_auction", "minute_bars", "lhb", "financial_pit", "ths_indices")
KIND = "research_snapshot_v1"


def _validate(snapshot):
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("kind") != KIND
        or not isinstance(snapshot.get("datasets"), dict)
        or not snapshot["datasets"]
        or set(snapshot["datasets"]) - set(DOMAINS)
        or any(not isinstance(value, dict) or not value for value in snapshot["datasets"].values())
        or fingerprint(snapshot["datasets"]) != snapshot.get("sha256")
    ):
        raise ValueError("研究快照指纹或数据域不匹配")
    return snapshot


def resolve_domain(snapshot, domain):
    if snapshot is None:
        return None
    datasets = _validate(snapshot)["datasets"]
    if domain not in datasets:
        raise KeyError(f"快照中未冻结 {domain}")
    return datasets[domain]


def _calendar(settings, pins):
    reader = PublicationReader(settings)
    dates = []
    if pins["market"]:
        history = reader.json(pins["market"])
        dates = [d for _, month in sorted(history["months"].items()) for d in month["calendar"]]
    if pins["closing"]:
        from .daily import closing_dates

        close = reader.json(pins["closing"])
        calendar = closing_dates(settings, close, close["tracking_from"], close["as_of"])
        if calendar is None:
            raise ValueError("盘后快照缺少可验证的独立交易日历")
        dates = [d for d in dates if d < close["tracking_from"]] + calendar
    if dates != sorted(set(dates)):
        raise ValueError("日历存在乱序或重复")
    return dates


def _capture(settings, domains):
    from .. import financial_canonical, minute_catalog, opening_auction, ths_index_store
    from .daily import daily_pins
    from .lhb import manifest_refs

    data = {}
    if "daily" in domains:
        pins = daily_pins(settings)
        if not pins["market"] and not pins["closing"]:
            raise FileNotFoundError("快照缺少日线发布")
        data["daily"] = pins
    if "opening_auction" in domains:
        data["opening_auction"] = opening_auction.releases(settings)
    if "minute_bars" in domains:

        def parts(get):
            entries = get(settings, "1900-01-01", "2199-12-31")
            return {p["day"]: {"version": p["version"], "ref": p["ref"]} for p in entries}

        base = parts(minute_catalog.partitions)
        derived = parts(minute_catalog.derived_partitions)
        if not base or derived.keys() - base.keys():
            raise ValueError("分钟基础发布缺失或与派生版本不一致")
        data["minute_bars"] = {"base": base, "post_derived": derived}
    if "lhb" in domains:
        data["lhb"] = manifest_refs(settings)
    if "financial_pit" in domains:
        release, months = financial_canonical.upstream(settings)
        canonical = financial_canonical.latest_release(settings)
        financial_canonical.validate_upstream(canonical, release, months)
        if not canonical or months.keys() != canonical["months"].keys():
            raise ValueError("冻结财务快照需要齐备且与上游一致的 V10")
        data["financial_pit"] = {"canonical": canonical["release"], "upstream": release}
    if "ths_indices" in domains:
        refs = ths_index_store._refs(settings)
        pins = data.get("daily") or daily_pins(settings)
        if not refs:
            raise FileNotFoundError("快照缺少同花顺指数发布")
        data["ths_indices"] = {"partitions": refs, "calendar": _calendar(settings, pins)}
    for key, value in data.items():
        if not value:
            raise FileNotFoundError(f"快照缺少 {key} 数据")
    return data


def freeze_snapshot(settings=None, *, domains=DOMAINS):
    """Read twice to reject concurrent pointer changes. Persist separately with save_snapshot."""
    settings = settings or load_settings()
    if isinstance(domains, str):
        domains = (domains,)
    domains = tuple(domains)
    if not domains or set(domains) - set(DOMAINS):
        raise ValueError("须选择有效数据域")
    data = _capture(settings, domains)
    if data != _capture(settings, domains):
        raise ValueError("冻结过程中有数据发布变更，请重新冻结")
    return dict(kind=KIND, datasets=data, sha256=fingerprint(data))


def load_snapshot(path, *, sha256=None):
    snapshot = _validate(json.loads(Path(path).read_bytes()))
    if sha256 is not None and sha256 != snapshot["sha256"]:
        raise ValueError("与指定研究快照不符")
    return snapshot


def save_snapshot(snapshot, path):
    """Publish once, allowing a verified identical retry."""
    _validate(snapshot)
    try:
        json_new(path, snapshot)
    except FileExistsError:
        load_snapshot(path, sha256=snapshot["sha256"])
    return Path(path)
