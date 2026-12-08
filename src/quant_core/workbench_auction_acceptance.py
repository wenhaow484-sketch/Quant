"""Read the frozen opening-auction acceptance for the workbench."""
import json
from typing import Any

from .config import Settings
from .published_experiments import PublicationReader


def auction_accepted_quality(settings: Settings) -> dict[str, Any] | None:
    """Return quality for the dated, audited release; newer unaudited dates are outside its scope."""
    from .auction_named_review import review_folder

    pointer = review_folder(settings).parent / "published_latest.json"
    if not pointer.is_file():
        return None
    ref = json.loads(pointer.read_bytes())["ref"]
    reader = PublicationReader(settings)
    release = reader.json(ref)
    contract = reader.json(release["publication_contract"])
    if not contract.get("audit"):
        return None
    audit = reader.json(contract["audit"])
    if audit.get("result") != "complete_for_trading_sessions":
        return None
    totals = audit["totals"]
    counts = release["statuses"]
    traded = counts.get("traded", 0)
    no_trade = counts.get("no_trade", 0)
    suspended = totals.get("confirmed_halt_and_zero_daily_turnover", 0)
    expected = release["expected"]
    usable = traded + no_trade
    pending = expected - usable - suspended
    if (release["manifests"] != audit["selected_manifests"]
            or (release["first"], release["last"]) != (audit["first"], audit["last"])
            or expected != totals["rows"] or usable != totals["final_verified"]
            or usable != release["usable"] or pending < 0
            or suspended != counts.get("suspended_missing_auction", 0)):
        raise ValueError("竞价发布与逐股验收报告不一致")
    return dict(first=release["first"], last=release["last"], expected=expected, usable=usable,
                traded=traded, no_trade=no_trade, suspended=suspended, pending=pending,
                version=ref["sha256"])
