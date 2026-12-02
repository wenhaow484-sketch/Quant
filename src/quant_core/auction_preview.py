"""Read dated stock MCP Markdown rows, preserving their displayed units and precision."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import re

from .ifind_mcp_auction_rows import AMT, VOL, payload

SHARE_SCALES = {"股":1, "万股":10000, "亿股":100000000}
CNY_SCALES = {"元":1, "万元":10000, "亿元":100000000}
CODE = re.compile(r"[0-9]{6}\.(?:SZ|SH|BJ)")
NUM = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def column(header, name, scales):
    for i, caption in enumerate(header):
        match = re.fullmatch(re.escape(name) + r"[（(]单位[：:]\s*([^）)]+)[）)]", caption)
        if match and match[1].strip() in scales:
            return i, match[1].strip()
    raise ValueError("missing_preview_auction_units")


@dataclass(frozen=True)
class Displayed:
    value: Decimal
    step: Decimal
    unit: str


def displayed(text, unit, scales):
    if text in ("", "--", "—"):
        return None
    if not NUM.fullmatch(text):
        raise ValueError("invalid_preview_number")
    dec = Decimal(text)
    scale = scales[unit]
    return Displayed(dec * scale, Decimal(1).scaleb(dec.as_tuple().exponent) * scale, unit)


def preview_rows(raw):
    data = payload(raw)
    lines = iter(data["answer"].splitlines())
    header = next((l.strip().strip("|").split("|") for l in lines
                   if l.startswith("|") and VOL in l and AMT in l), None)
    if header is None or not next(lines, "").startswith("|---"):
        raise ValueError("missing_preview_table")
    vi, vu = column(header,VOL,SHARE_SCALES)
    ai, au = column(header,AMT,CNY_SCALES)
    ci = header.index("证券代码")
    di = header.index("日期") if "日期" in header else None
    fixed = str(raw["requested_day"]).replace("-","")
    if di is None:
        params = data.get("indicators_params",{})
        if any(str(params.get(k,{}).get("交易日期","")).replace("-","") != fixed for k in (AMT,VOL)):
            raise ValueError("unverified_preview_date")
    found = {}
    for line in lines:
        if not line.startswith("|"):
            break
        cells = [v.strip() for v in line.strip().removeprefix("|").removesuffix("|").split("|")]
        if len(cells)!=len(header) or not CODE.fullmatch(cells[ci]):
            raise ValueError("malformed_preview_row")
        ds = cells[di].replace("-","") if di is not None else fixed
        if not re.fullmatch(r"[0-9]{8}",ds):
            raise ValueError("invalid_preview_date")
        key = (cells[ci],date.fromisoformat(ds).isoformat())
        if key in found:
            raise ValueError("duplicate_preview_key")
        found[key]=(displayed(cells[vi],vu,SHARE_SCALES),displayed(cells[ai],au,CNY_SCALES))
    return found


def unique_pair(volume, amount, opening, *, calibrated_volume=False):
    """Return shares and CNY only when the units/rounding bounds select one integer.

    The optional calibrated path is for renderers verified to round 万股 to four
    decimal places before trimming trailing zeros. The caller must bind that test.
    """
    if volume is None or amount is None:
        return None
    vstep=volume.step
    if calibrated_volume and volume.unit == "万股":
        vstep=min(Decimal(1), vstep)
    lo=max(Decimal(0),volume.value-vstep/2)
    hi=volume.value+vstep/2
    if lo==0 and hi<1 and amount.value==0:
        return 0, Decimal("0.00")
    if opening is None or not opening.is_finite() or opening<=0 or opening!=opening.quantize(Decimal(".01")):
        return None
    lo=max(lo,(amount.value-amount.step/2)/opening)
    hi=min(hi,(amount.value+amount.step/2)/opening)
    lower=lo.to_integral_value(rounding=ROUND_CEILING)
    upper=hi.to_integral_value(rounding=ROUND_FLOOR)
    if lower!=upper or lower<0:
        return None
    return int(lower),(lower*opening).quantize(Decimal(".01"))


def preview_observation(row, volume, amount):
    """Validate a single-day MCP preview against the frozen ordinary daily bar."""
    from .opening_auction import number, observation

    if volume is None and amount is None:
        return None, None, None, None, "missing_value"
    if volume is None or amount is None or volume.unit not in {"股", "万股"}:
        return None, None, None, None, "preview_precision_unverified"
    opening = number(row.open)
    pair = unique_pair(volume, amount, opening, calibrated_volume=True)
    if pair is None or Decimal(pair[0]) != volume.value:
        return None, None, None, None, "preview_precision_unverified"
    price, shares, cny, _, status = observation(row, pair)
    if status == "no_trade":
        return None, shares, cny, None, status
    if status == "traded":
        return price, shares, cny, "auction_shares_times_unadjusted_open", status
    return None, None, None, None, status


def check_calibration(reader, reference):
    audit = reader.json(reference)
    units = audit["by_volume_unit"]
    if (any(units[u]["numeric"] < 1 or units[u]["volume_diff"] != 0 for u in ("股", "万股"))
            or audit["counts"]["calibrated_resolved"] < 1 or audit["counts"]["calibrated_wrong"] != 0):
        raise ValueError("unverified_ifind_preview_precision")


def scoped_preview_rows(raw, day, requested, daily):
    """Keep each named historical security. Validate the project's documented code change."""
    from .identity_alias import OLD, ALIAS, EFFECTIVE, SECURITY_ID

    rows = preview_rows(raw)
    if any(d != day for _, d in rows):
        raise ValueError("unexpected_preview_date")
    hits = {code: value for (code, _), value in rows.items() if code in requested}
    if (day < EFFECTIVE and OLD in requested and OLD not in hits and (ALIAS, day) in rows
            and ALIAS not in daily and OLD in daily and not daily[OLD].identity_warning
            and daily[OLD].security_id == SECURITY_ID):
        value = rows[(ALIAS, day)]
        # The issuer's verified identity plus this day's ordinary opening price
        # independently tie the returned successor code to the historical quote.
        if preview_observation(daily[OLD], *value)[-1] == "traded":
            hits[OLD] = value
    return hits


def selected_preview_rows(reader, manifest, day, daily):
    """Read just the members chosen for a release, always from the original receipt."""
    from .opening_auction import FIELDS, KIND

    if manifest["day"] != day or manifest["indicators"] != list(FIELDS):
        raise ValueError("wrong_preview_auction_day")
    check_calibration(reader, manifest["calibration"])
    for batch in manifest["batches"]:
        ref = batch["ref"]
        if ref["path"] != f"raw/ifind_mcp/{KIND}/{day}/{ref['sha256']}.json":
            raise ValueError("wrong_preview_raw_location")
        raw = reader.json(ref)
        if (raw["requested_day"] != day or raw["provider"] != "ifind_stock_mcp"
                or raw["endpoint"] != "get_stock_performance"):
            raise ValueError("wrong_preview_raw_scope")
        requested = set(CODE.findall(raw["query"]))
        rows = scoped_preview_rows(raw, day, requested, daily)
        for code in batch["codes"]:
            yield code, rows[code], ref["sha256"], raw["received_at"]
