"""Parse announcement metadata without assigning a point-in-time release timestamp."""

import re
from datetime import date, datetime

from .notice_evidence_scope import FIELDS, query, require

PROHIBITED = {"pdfurl", "url", "downloadurl", "reportcontent", "content", "access_token", "refresh_token"}


def metadata_only(value):
    if isinstance(value, dict):
        return all(k.lower() not in PROHIBITED and metadata_only(v) for k, v in value.items())
    if isinstance(value, list):
        return all(metadata_only(v) for v in value)
    return not (isinstance(value, str) and re.search(r"https?://", value, re.I))


def precision(value):
    if value is None or value == "":
        return "missing"
    raw = str(value).strip()
    if re.fullmatch(r"\d{8}|\d{4}-\d{2}-\d{2}", raw):
        try:
            date.fromisoformat(raw)
        except ValueError:
            return "unknown"
        return "date"
    if re.fullmatch(r"\d{14}", raw):
        raw = raw[:8] + "T" + raw[8:]
    if not re.fullmatch(r"\d{4}-?\d{2}-?\d{2}[T ]\d\d:?\d\d(?::?\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?", raw):
        return "unknown"
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return "unknown"
    if not any((stamp.hour, stamp.minute, stamp.second, stamp.microsecond)):
        return "midnight_ambiguous"
    part = re.split(r"[T ]", raw)[1]
    part = re.split(r"Z|[+-]", part)[0]
    return "fraction" if "." in part else "second" if len(part.replace(":", "")) == 6 else "minute"


def _rows(table, names):
    if isinstance(table, dict):
        if not table:
            return []
        if not any(isinstance(v, list) for v in table.values()):
            return [table]
        require(
            all(isinstance(v, list) for v in table.values()) and len({len(v) for v in table.values()}) == 1,
            "unequal_columns",
        )
        return [dict(zip(table, values, strict=True)) for values in zip(*table.values(), strict=True)]
    require(isinstance(table, list), "table_shape")
    if all(isinstance(row, dict) for row in table):
        return table
    # Positional data need explicit, unambiguous names in the response itself.
    require(
        len(names) == len(set(names)) == len(FIELDS)
        and set(names) == set(FIELDS)
        and all(isinstance(row, list) and len(row) == len(names) for row in table),
        "unnamed_columns",
    )
    return [dict(zip(names, row, strict=True)) for row in table]


def parse(reply, index):
    request = query(index)
    require(isinstance(reply, dict) and metadata_only(reply), "non_metadata")
    code = reply.get("errorcode")
    require(type(code) is int, "errorcode")
    if code == -4001 and not reply.get("tables"):
        return dict(status="no_data", rows=[], code=code)
    if code != 0:
        return dict(status="provider_error", rows=[], code=code)
    tables = reply.get("tables")
    require(isinstance(tables, list), "tables")
    names = [x.get("itemid") for x in reply.get("datatype") or [] if isinstance(x, dict)]
    rows = []
    for block in tables:
        require(isinstance(block, dict), "block")
        outer = block.get("thscode")
        require(outer in (None, request["codes"]) or "table" not in block, "unexpected_outer_code")
        for item in _rows(block.get("table", block), names):
            require(set(item) <= set(FIELDS), "unexpected_columns")
            symbol = item.get("thscode", outer)
            require(symbol == request["codes"], "unexpected_code")
            published = date.fromisoformat(str(item["reportDate"])).isoformat()
            require(request["beginrDate"] <= published <= request["endrDate"], "outside_window")
            require(isinstance(item.get("reportTitle"), str) and item["reportTitle"].strip(), "title")
            values = {key: item.get(key) for key in FIELDS}
            require(all(v is None or type(v) in (int, str) for v in values.values()), "metadata_shape")
            values["thscode"] = symbol
            rows.append(values | dict(ctime_precision=precision(values["ctime"]), pit_verified=False))
    return dict(status="observed" if rows else "no_data", rows=rows, code=code)
