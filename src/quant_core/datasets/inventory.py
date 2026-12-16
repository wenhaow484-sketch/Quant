"""Published inventory reads."""

from __future__ import annotations

from pathlib import Path
from typing import Any


from ..config import PROJECT_ROOT, Settings, load_settings
from ..infra.publication import PublicationReader


from .financial import FINANCIAL_LATEST_VERSION


def dataset_inventory(settings: Settings | None = None) -> dict[str, dict[str, Any]]:
    """返回当前数据仓内各正式域的只读可用状态与推荐读入口，供新会话 AI 与工作台快速摸底。"""
    import json

    from .. import (
        closing_update,
        early_financial_live,
        lhb_catalog,
        market_factor_store,
        minute_catalog,
        opening_auction,
    )

    resolved = settings or load_settings()
    reader = PublicationReader(resolved)
    inventory: dict[str, dict[str, Any]] = {}

    hist_months: list[str] = []
    hist_core_months = 0
    try:
        _, mf_body = market_factor_store.current_market(resolved)
        if isinstance(mf_body, dict):
            hist_months = sorted(str(m) for m in (mf_body.get("months") or {}))
            hist_core_months = len(mf_body.get("core_months") or {})
    except (OSError, ValueError, KeyError):
        hist_months = []
    inventory["historical_daily"] = {
        "available": bool(hist_months),
        "months": len(hist_months),
        "core_months": hist_core_months or len(hist_months),
        "first_month": hist_months[0] if hist_months else None,
        "latest_month": hist_months[-1] if hist_months else None,
        "reader": "quant_core.data_api.read_daily / read_research_panel",
    }

    closing = closing_update.latest(resolved)
    inventory["closing_daily"] = {
        "available": closing is not None,
        "sessions": len(closing["dates"]) if closing else 0,
        "first_day": closing["dates"][0] if closing and closing["dates"] else None,
        "latest_day": closing["as_of"] if closing else None,
        "reader": "quant_core.data_api.read_closing_day / read_closing_range",
    }

    from .. import closing_monthly

    archived = sorted(closing_monthly.latest(resolved))
    if archived:
        inventory["closing_monthly"] = dict(
            available=True,
            months=len(archived),
            first_month=archived[0],
            latest_month=archived[-1],
            reader="quant_core.data_api.read_closing_month",
        )
    auction_releases = opening_auction.releases(resolved)
    auction_days = sorted(auction_releases)
    inventory["opening_auction"] = {
        "available": bool(auction_days),
        "sessions": len(auction_days),
        "first_day": auction_days[0] if auction_days else None,
        "latest_day": auction_days[-1] if auction_days else None,
        "reader": "quant_core.data_api.read_auction(verified_only=True)",
    }

    minute_db = minute_catalog.location(resolved)
    minute_parts = (
        minute_catalog.partitions(resolved, "2000-01-01", "2100-01-01") if minute_db.is_file() else []
    )
    inventory["minute_bars"] = {
        "available": bool(minute_parts),
        "sessions": len(minute_parts),
        "first_day": minute_parts[-1]["day"] if minute_parts else None,
        "latest_day": minute_parts[0]["day"] if minute_parts else None,
        "reader": "quant_core.data_api.read_minute",
    }

    lhb_info = (
        lhb_catalog.status(resolved, billing=False) if lhb_catalog.db_path(resolved).is_file() else None
    )
    inventory["lhb"] = {
        "available": bool(lhb_info and lhb_info.get("sessions")),
        "sessions": int(lhb_info["sessions"]) if lhb_info else 0,
        "first_day": str(lhb_info["first"]) if lhb_info and lhb_info.get("first") else None,
        "latest_day": str(lhb_info["last"]) if lhb_info and lhb_info.get("last") else None,
        "reader": "quant_core.data_api.read_lhb",
    }

    from .. import financial_canonical, ths_index_store

    try:
        upstream, months = financial_canonical.upstream(resolved)
        canonical = financial_canonical.latest_release(resolved)
        financial_canonical.validate_upstream(canonical, upstream, months)
        # A config file alone is not a publication. Check the latest real output as well.
        fin_months = sorted(months)
        if not fin_months:
            raise ValueError("empty_financial_release")
        latest = fin_months[-1]
        month = reader.json(months[latest])
        reader.file(month["outputs"]["factor_changes"])
        if canonical and latest in canonical["months"]:
            reader.file(canonical["months"][latest]["data"])
        inventory["financial_pit"] = dict(
            available=True,
            latest_version=FINANCIAL_LATEST_VERSION,
            months=len(fin_months),
            first_month=fin_months[0],
            latest_month=latest,
            upstream_sha256=upstream["sha256"],
            materialized=len((canonical or {}).get("months", {})),
            reader="quant_core.data_api.read_financial",
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        inventory["financial_pit"] = dict(
            available=False,
            latest_version=None,
            months=0,
            first_month=None,
            latest_month=None,
            reason=type(error).__name__,
            reader="quant_core.data_api.read_financial",
        )

    ths = ths_index_store._refs(resolved)
    inventory["ths_indices"] = dict(
        available=any(rec["domain"] == "quotes" for rec in ths),
        partitions=len(ths),
        first_day=min((rec["first_date"] for rec in ths if rec["domain"] == "quotes"), default=None),
        latest_day=max((rec["last_date"] for rec in ths if rec["domain"] == "quotes"), default=None),
        reader="quant_core.data_api.read_ths_index_ranking",
    )

    early_fin_pin = Path(PROJECT_ROOT) / "config" / "early_financial_release_v2.json"
    early_fin_months: list[str] = []
    if early_fin_pin.is_file():
        try:
            early_ref = json.loads(early_fin_pin.read_bytes())
            early_report, _, _ = early_financial_live.current(reader, early_ref)
            early_fin_months = sorted(str(m) for m in (early_report.get("months") or {}))
        except (OSError, ValueError, KeyError):
            early_fin_months = []
    inventory["early_financial"] = {
        "available": bool(early_fin_months),
        "months": len(early_fin_months),
        "first_month": early_fin_months[0] if early_fin_months else None,
        "latest_month": early_fin_months[-1] if early_fin_months else None,
        "reader": "quant_core.early_financial_live.current",
    }
    return inventory
