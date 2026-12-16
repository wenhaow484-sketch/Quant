"""Published indices reads."""

from __future__ import annotations

from datetime import date
from typing import Any


from ..config import Settings, load_settings
from .snapshots import resolve_domain


def ths_index_status(settings: Settings | None = None) -> dict[str, Any]:
    """Local publication dates for the index directory, quotes and independently checked lists."""
    from .. import ths_index_store

    return ths_index_store.status((settings or load_settings()))


def read_ths_index_directory(settings: Settings, day: str, *, snapshot=None) -> list[dict]:
    """Last directory observed for an effective date on or before day. Each row carries that date."""
    from .. import ths_index_store

    return ths_index_store.published_directory(
        settings, date.fromisoformat(day).isoformat(), pins=resolve_domain(snapshot, "ths_indices")
    )


def read_ths_index_ranking(settings: Settings, day: str, group: str, *, snapshot=None) -> list[dict]:
    """Indices in the selected list, including rows with missing quotes or breadth on this date."""
    from .. import ths_index_members, ths_index_store

    pins = resolve_domain(snapshot, "ths_indices")
    allowed = {"combined", "concept", "industry"} if group == "combined" else {group}
    directory = {}
    # Insert the directly matched screen rows last so their evidence takes precedence.
    for entry in sorted(
        read_ths_index_directory(settings, day, snapshot=snapshot), key=lambda r: r["group"] == "combined"
    ):
        if (
            entry["group"] in allowed
            and (not entry["start_date"] or str(entry["start_date"]) <= day)
            and (not entry["end_date"] or str(entry["end_date"]) > day)
        ):
            directory[entry["index_code"]] = entry
    if not directory:
        return []
    quotes = {r["index_code"]: r for r in ths_index_store.read_quotes(settings, day, pins=pins)}
    breadth = {r["index_code"]: r for r in ths_index_members.read_breadth(settings, day, pins=pins)}
    rows = []
    for code, entry in directory.items():
        price = quotes.get(code, {})
        counts = breadth.get(code, {})
        rows.append(
            entry
            | price
            | counts
            | {
                "trade_date": day,
                "directory_date": entry["trade_date"],
                "scope": entry["scope"],
                "directory_scope": entry["scope"],
                "breadth_scope": counts.get("scope"),
                "quote_receipt_id": price.get("receipt_id"),
                "breadth_receipt_id": counts.get("receipt_id"),
            }
        )
    return sorted(
        rows, key=lambda r: (r.get("pct_change") is None, -(r.get("pct_change") or 0), r["index_code"])
    )


def read_ths_index_members(
    settings: Settings, day: str, index_code: str, kind: str = "index", *, snapshot=None
) -> list[dict]:
    from .. import ths_index_members

    if kind not in {"index", "block"}:
        raise ValueError("kind must be index or block")
    return ths_index_members.read_members(
        settings,
        date.fromisoformat(day).isoformat(),
        index_code,
        kind=kind,
        pins=resolve_domain(snapshot, "ths_indices"),
    )


def ths_index_member_coverage(settings: Settings, day: str) -> dict:
    from .. import ths_index_members

    return ths_index_members.coverage_status(settings, day=date.fromisoformat(day).isoformat())


def ths_index_continuity(settings: Settings) -> dict:
    from ..ths_index_continuity import continuity_status

    return continuity_status(settings)


def ths_index_quote_coverage(settings: Settings, start: str, end: str, *, wind: bool = False) -> dict:
    """Count complete and partial published index-days against the known index lifetimes."""
    from ..ths_index_job import coverage

    return coverage(settings, start, end, wind=wind)


def ths_index_interval_status(settings: Settings, start: str, end: str) -> dict:
    from ..ths_index_members import interval_status

    return interval_status(settings, start, end)
