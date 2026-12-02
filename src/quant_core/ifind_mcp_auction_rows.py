"""Decode iFinD stock MCP auction exports with their original units and dates."""
import base64
import csv
import io
import json
import re
from decimal import Decimal

VOL = "开盘集合竞价成交量"
AMT = "开盘集合竞价成交额"


def volume_only_rows(raw, saved_csv=None):
    """Replay an enterprise opening-volume response, preserving explicit blanks and display precision."""
    from datetime import date
    from .auction_preview import CODE, SHARE_SCALES, column, displayed

    info = payload(raw)
    fields = info.get("indicators_params") or {}
    if str(fields.get(VOL, {}).get("单位","")).strip() != "股" or AMT in fields:
        raise ValueError("wrong_dedicated_volume_indicator_or_unit")
    if saved_csv is not None:
        data = base64.b64decode(saved_csv["content_b64"], validate=True)
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("gb18030")
        rows = iter(csv.reader(io.StringIO(text)))
        header = [s.strip() for s in next(rows, [])]
        vi, unit = header.index(VOL), "股"
    else:
        lines = iter(info["answer"].splitlines())
        def parts(line):
            return [v.strip() for v in line.strip().removeprefix("|").removesuffix("|").split("|")]
        header = next((parts(line) for line in lines if line.startswith("|") and VOL in line), [])
        if not next(lines,"").startswith("|-"):
            raise ValueError("missing_dedicated_volume_table")
        vi, unit = column(header, VOL, SHARE_SCALES)
        def values():
            for line in lines:
                if not line.startswith("|"):
                    break
                yield parts(line)
        rows = values()
    ci = header.index("证券代码")
    di = next((header.index(k) for k in ("日期","交易日期") if k in header), None)
    fixed = str(fields[VOL].get("交易日期","")).replace("-","")
    if di is None and (not re.fullmatch(r"\d{8}", fixed) or fixed != raw["requested_day"].replace("-","")):
        raise ValueError("undated_volume_table")
    result = {}
    for row in rows:
        if not row or not any(str(x).strip() for x in row):
            continue
        if "证券代码" in row and VOL not in row:
            break
        if len(row) != len(header) or not CODE.fullmatch(row[ci].strip()):
            raise ValueError("malformed_dedicated_volume_table")
        day = date.fromisoformat(row[di].strip() if di is not None else fixed).isoformat()
        key = (day, row[ci].strip())
        if key in result:
            raise ValueError("duplicate_dedicated_volume_key")
        text = row[vi].strip()
        shares = None
        if text not in ("", "--", "—"):
            if saved_csv is not None:
                value = Decimal(text)
                exact = True
            else:
                reported = displayed(text, unit, SHARE_SCALES)
                value, exact = reported.value, reported.step <= 1
            if not value.is_finite() or value != value.to_integral_value() or value < 0 or value >= 2**63:
                raise ValueError("invalid_dedicated_share_count")
            if exact:
                shares = int(value)
        result[key] = shares
    return result

def payload(raw):
    result = raw["result"]
    if result.get("isError") or len(result["content"]) != 1:
        raise ValueError("ifind_tool_error")
    body = json.loads(result["content"][0]["text"])
    if body.get("code") != 1:
        msg = str(body.get("msg",""))+" "+str(body.get("subMsg",""))
        if any(k in msg for k in ("额度耗尽","额度不足","次数已用完","余额不足","已过期","密钥无效")):
            raise ValueError("provider_entitlement")
        raise ValueError("ifind_provider_error_" + str(body.get("code")))
    return body["data"]

def amount(text):
    text = text.strip()
    if text in ("", "--", "—"):
        return None
    value = Decimal(text)
    if not value.is_finite():
        raise ValueError("nonfinite_auction_value")
    return str(value)

def export_rows(raw, csv_record=None):
    data = payload(raw)
    units = data.get("indicators_params") or {}
    if [units.get(k, {}).get("单位","").strip() for k in (VOL,AMT)] != ["股","元"]:
        raise ValueError("unverified_export_units")
    if csv_record is not None:
        blob = base64.b64decode(csv_record["content_b64"], validate=True)
        try:
            decoded = blob.decode("utf-8-sig")
        except UnicodeDecodeError:
            decoded = blob.decode("gb18030")
        rows = iter(csv.reader(io.StringIO(decoded)))
        header = next(rows)
    else:
        lines = (line.strip().strip("|").split("|") for line in data["answer"].splitlines() if line.startswith("|"))
        header = next(lines, [])
        next(lines, None)
        rows = lines
        header = [h.replace(VOL+"（单位：股）",VOL).replace(AMT+"（单位：元）",AMT) for h in header]
        if "单位" in "".join(header):
            raise ValueError("rounded_markdown_units")
    required = ("证券代码",VOL,AMT)
    if any(header.count(k) != 1 for k in required):
        raise ValueError("missing_exact_auction_columns")
    code_i,v_i,a_i = [header.index(k) for k in required]
    date_i = header.index("日期") if "日期" in header else None
    fixed = str(raw.get("requested_day","")).replace("-","")
    if date_i is None and (not re.fullmatch(r"\d{8}",fixed) or
            any(str(units[k].get("交易日期","")).replace("-","") != fixed for k in (VOL,AMT))):
        raise ValueError("unverified_export_date")
    seen = set()
    for row in rows:
        if not row:
            continue
        if row[0] == "证券代码" and VOL not in row and AMT not in row:
            break  # the following table is board membership
        if "所属板块" in header and len(row) == 3 and row[2] in ("深证A股","上证A股","全部A股"):
            continue
        if len(row) != len(header):
            raise ValueError("malformed_auction_export_row")
        code = row[code_i].strip()
        d = row[date_i].strip().replace("-","") if date_i is not None else fixed
        if not re.fullmatch(r"[0-9]{6}\.(SZ|SH|BJ)",code) or not re.fullmatch(r"[0-9]{8}", d):
            raise ValueError("invalid_auction_export_key")
        if (code,d) in seen:
            raise ValueError("duplicate_auction_export_key")
        seen.add((code,d))
        yield code, d[:4]+"-"+d[4:6]+"-"+d[6:], amount(row[v_i]), amount(row[a_i])
