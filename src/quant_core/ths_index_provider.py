"""Official iFinD sources for the A-share board and index research catalogue."""

import math
import re
from datetime import date, datetime

from .ifind_auction_job import Client


# Official iFinD data_pool report p03291. The broad parent also contains indices
# outside mainland A shares and is unsuitable as the desktop screen universe.
DIRECTORIES = {
    "concept": "081001109008",
    "industry": "081001109001001",
}
POOL_FIELDS = tuple(f"p03291_f00{i}" for i in range(1, 5))
LIFECYCLE_FIELDS = ("ths_enable_date_index", "ths_delist_date_index")
HQ_FIELDS = ("pre_close", "open", "high", "low", "close", "volume", "amt")
SCOPES = {
    "concept": "ifind_dated_a_share_concept_directory",
    "industry": "ifind_dated_a_share_industry_l2_directory",
    "combined": "client_combined_screen_sample_2026-12-02",
    "wind": "client_wind_screen_sample_2026-12-02",
}
# Included by the vendor's concept directory, these five are broad market
# sample-stock baskets. Preserve them in Raw and exclude them from concept rows.
BENCHMARK_BASKETS = frozenset({"883300.TI", "883301.TI", "883302.TI", "883303.TI", "883304.TI"})
SCREEN_DAY = "2026-12-02"
# The displayed order is the user's selection. Board identifiers and index
# identifiers are independent iFinD entities and must not be joined by name.
SCREEN_BOARDS = {
    "886058.TI": (1, "001042_309090"),  # 华为昇腾
    "886040.TI": (2, "001042_309059"),  # MLOps概念
    "886094.TI": (3, "001042_309170"),  # 华为盘古
    "885982.TI": (4, "001042_308887"),  # 华为欧拉
    "885980.TI": (5, "001042_308883"),  # 华为鲲鹏
    "881271.TI": (6, "001035T10T1004"),  # IT服务
    "886034.TI": (7, "001042_309050"),  # 数字水印
    "885459.TI": (8, "001042_300756"),  # 网络安全
    "885942.TI": (9, "001042_308801"),  # 数据安全
    "885844.TI": (10, "001042_308531"),  # 国产操作系统
    "886013.TI": (11, "001042_309020"),  # 信创
    "885362.TI": (12, "001042_300419"),  # 云计算
    "885956.TI": (13, "001042_308606"),  # 智慧政务
    "881132.TI": (14, "00103511102"),  # 黑色家电
    "885881.TI": (15, "001042_308634"),  # 云办公
    "885998.TI": (16, "001042_308977"),  # F5G概念
}
WIND_SAMPLE = {"883900.TI": "昨日涨停表现", "883404.TI": "同花顺情绪指数"}


def _iso(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("invalid ISO trading date")
    return value


def _codes(codes):
    if isinstance(codes, str):
        raise ValueError("expected a sequence of index codes")
    values = tuple(codes)
    if not values or any(not isinstance(c, str) or not re.fullmatch(r"[0-9]{6}\.TI", c) for c in values):
        raise ValueError("invalid iFinD index code")
    if len(set(values)) != len(values):
        raise ValueError("duplicate index codes")
    return values


def _tables(reply):
    if reply.get("errorcode") != 0 or not isinstance(reply.get("tables"), list):
        raise ValueError("invalid iFinD table response")
    return reply["tables"]


def _columns(table, fields, length):
    if not isinstance(table, dict) or any(
        not isinstance(table.get(key), list) or len(table[key]) != length for key in fields
    ):
        raise ValueError("inconsistent iFinD column lengths")
    return zip(*(table[key] for key in fields), strict=True)


def _directory_symbols(reply, day):
    symbols = {}
    for item in _tables(reply):
        table = item.get("table", {})
        days = table.get(POOL_FIELDS[0])
        if not isinstance(days, list):
            raise ValueError("missing dated directory")
        for raw_day, code, name, _ in _columns(table, POOL_FIELDS, len(days)):
            if _iso(raw_day.replace("/", "-")) != day or code in symbols:
                raise ValueError("directory date or uniqueness mismatch")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("missing index name")
            symbols[code] = name.strip()
    _codes(symbols)
    return symbols


def _lifecycle(reply, requested):
    dates = {}
    for item in _tables(reply):
        code = item["thscode"]
        if code not in requested or code in dates:
            raise ValueError("unexpected lifecycle index")
        values, = _columns(item["table"], LIFECYCLE_FIELDS, 1)
        start, end = (
            datetime.strptime(str(value), "%Y%m%d").date().isoformat() if value is not None else None
            for value in values
        )
        if start and end and end < start:
            raise ValueError("inverted index lifecycle")
        dates[code] = (start, end)
    return dates


def quote_rows(payload, codes, start, end):
    """Normalize only returned observations. A missing amount stays unknown."""
    expected = set(_codes(codes))
    if _iso(end) < _iso(start):
        raise ValueError("inverted quote range")
    seen = set()
    rows = []
    for item in _tables(payload):
        code, days = item["thscode"], item["time"]
        if code not in expected or not isinstance(days, list):
            raise ValueError("unexpected quote index or dates")
        for day, values in zip(days, _columns(item["table"], HQ_FIELDS, len(days)), strict=True):
            if not start <= _iso(day) <= end or (code, day) in seen:
                raise ValueError("quote date or uniqueness mismatch")
            seen.add((code, day))
            if all(v is None for v in values):
                continue
            if any(type(v) not in (int, float) or not math.isfinite(v) for v in values if v is not None):
                raise ValueError("invalid numeric quote field")
            row = dict(zip(HQ_FIELDS, values, strict=True))
            row["amount"] = row.pop("amt")
            rows.append(dict(index_code=code, trade_date=day, **row))
    return rows


class ThsIndexProvider:
    """Access licensed iFinD through the project's HTTPS and credential guard."""

    def __init__(self, client=None):
        self.client = client if client is not None else Client()
        self._owns_client = client is None

    def close(self):
        if self._owns_client:
            self.client.http.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def quota(self):
        reply = self.client.request("get_data_volume", {})
        if reply.get("errorcode") != 0:
            raise ValueError("invalid iFinD quota response")
        result = {}
        for category, label in (("basic", "BasicDataStat"), ("market", "QuotesDataStat")):
            stat = reply["tables"][label]
            limit, used = int(stat["limit"]), int(stat["usage"])
            if min(limit, used) < 0:
                raise ValueError("negative iFinD quota")
            result[category] = {"limit": limit, "used": used, "remaining": max(0, limit - used)}
        return result

    def directory(self, day):
        _iso(day)
        raw = {"as_of": day, "requests": [], "dataVol": 0}

        def collect(endpoint, body):
            reply = self.client.request(endpoint, body)
            raw["requests"].append({"endpoint": endpoint, "body": body, "response": reply})
            raw["dataVol"] += int(reply["dataVol"])
            return reply

        by_group = {}
        for group, block in DIRECTORIES.items():
            reply = collect("data_pool", {
                "reportname": "p03291",
                "functionpara": {"date": day.replace("-", ""), "blockname": block, "iv_type": "allcontract"},
                "outputpara": ",".join(POOL_FIELDS),
            })
            symbols = _directory_symbols(reply, day)
            if group == "concept":
                symbols = {code: name for code, name in symbols.items() if code not in BENCHMARK_BASKETS}
            by_group[group] = symbols

        names = {code: name for symbols in by_group.values() for code, name in symbols.items()}
        codes = sorted(names.keys() | WIND_SAMPLE.keys())
        dates = {}
        for offset in range(0, len(codes), 200):
            batch = codes[offset:offset + 200]
            reply = collect("basic_data_service", {
                "codes": ",".join(batch),
                "indipara": [{"indicator": key, "indiparams": []} for key in LIFECYCLE_FIELDS],
            })
            dates.update(_lifecycle(reply, batch))

        if day == SCREEN_DAY:
            by_group["combined"] = {code: names[code] for code in SCREEN_BOARDS if code in names}
        by_group["wind"] = {}
        for code, name in WIND_SAMPLE.items():
            start, end = dates.get(code, (None, None))
            if day == SCREEN_DAY or (start is not None and start <= day and (end is None or day < end)):
                by_group["wind"][code] = name

        rows = []
        for group, symbols in by_group.items():
            for code, name in symbols.items():
                priority, block_code = SCREEN_BOARDS.get(code, (None, None))
                start, end = dates.get(code, (None, None))
                rows.append({
                    "index_code": code, "name": name, "group": group, "block_code": block_code,
                    "priority": priority, "start_date": start, "end_date": end, "scope": SCOPES[group],
                    "source_category": DIRECTORIES.get(group), "directory_as_of": day,
                })
        return rows, raw

    def quotes(self, codes, start, end):
        if _iso(end) < _iso(start):
            raise ValueError("inverted quote range")
        return self.client.request("history_data", {"reqBody": {
            "codes": ",".join(_codes(codes)), "indicators": ",".join(HQ_FIELDS),
            "startdate": start, "enddate": end, "functionpara": {"Fill": "Blank"},
        }})
