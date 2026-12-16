"""Frozen independent spot checks against the exchanges' public disclosure pages."""

from decimal import Decimal
import json
import re

import duckdb
import requests

from .infra.artifacts import utc_now
from .lhb_collect import folder
from .lhb_source import DETAIL, KIND, LIST, get_receipt, read_frame
from .infra.publication import update_pointer, write_object
from .infra.artifacts import file_reference
from .minute_source import store_wire
from .infra.publication import PublicationReader

DAY = "2025-01-02"
SH_PAGE = "https://www.sse.com.cn/disclosure/diclosure/public/dailydata/detail.shtml?refType=1&secCode=600191&tradeDate=20250102"
SZ_PAGE = "https://www.szse.cn/disclosure/deal/public/index.html"
SH_URL = "https://query.sse.com.cn/marketdata/tradedata/queryTradeOpenInfo.do"
SZ_URL = "https://www.szse.cn/api/report/ShowReport/data"
SAMPLES = {
    "sh": (
        SH_URL,
        SH_PAGE,
        dict(
            orderB="desc", orderS="desc", Token="QUERY", tradeDate="20250102", refType="1", secCode="600191"
        ),
    ),
    "sz": (
        SZ_URL,
        SZ_PAGE,
        dict(
            SHOWTYPE="JSON",
            CATALOGID="1842_xxpl_after",
            TABKEY="tab1",
            txtStart=DAY,
            txtEnd=DAY,
            txtDMorJC="001314",
        ),
    ),
    **{
        key: (
            SZ_URL,
            SZ_PAGE,
            dict(
                SHOWTYPE="JSON",
                CATALOGID="1842_detal",
                TABKEY="tab1,tab2",
                DQRQ=DAY,
                ZQDM="001314",
                ZBDM=value,
            ),
        )
        for key, value in (("sz_change", "0901"), ("sz_turn", "0903"))
    },
}


def public_record(settings, sample):
    root = settings.raw / KIND / "exchange_checks" / DAY / sample
    ptr = root / "receipt.json"
    reader = PublicationReader(settings)
    url, page, params = SAMPLES[sample]
    if ptr.exists():
        ref = json.loads(ptr.read_bytes())
        rec = reader.json(ref)
        if rec["params"] != params or rec["source"] != url:
            raise ValueError("wrong_lhb_exchange_sample")
        return ref, json.loads(reader.file(rec["wire"]).read_bytes())
    with requests.get(
        url,
        params=params,
        headers={"Referer": page, "User-Agent": "Mozilla/5.0"},
        timeout=25,
        allow_redirects=False,
        stream=True,
    ) as resp:
        if resp.status_code != 200:
            raise ValueError("exchange_public_page_status_" + str(resp.status_code))
        body = bytearray()
        for item in resp.iter_content(65536):
            body.extend(item)
            if len(body) > 2_000_000:
                raise ValueError("unexpected_exchange_sample_size")
        data = json.loads(body)
        wire = store_wire(root, body, ".json")
        receipt = dict(
            source=url, page=page, params=params, retrieved_at=utc_now(), wire=file_reference(settings, wire)
        )
    ref = write_object(settings, root / "receipts", receipt)
    update_pointer(ptr, ref)
    return ref, data


def num(x):
    return Decimal(str(x).split(" ")[0].replace(",", ""))


def compare(settings):
    sources = {name: public_record(settings, name) for name in SAMPLES}
    panda = {name: get_receipt(settings, name, DAY) for name in (LIST, DETAIL)}
    with duckdb.connect(config={"threads": 1}) as db:
        events = read_frame(settings, panda[LIST][1], db)
        seats = read_frame(settings, panda[DETAIL][1], db)
    checks = []

    def check(source, field, got, expected, **key):
        comparable = got.quantize(Decimal("0.01")) if field.endswith("_percent") else got
        checks.append(
            dict(
                sample=source,
                field=field,
                actual=str(got),
                exchange=str(expected),
                equal=got == expected,
                agrees_at_display_precision=comparable == expected,
                **key,
            )
        )

    def seat(source, code, kind, side, rank, agency, buy=None, sell=None):
        hit = seats[
            seats.symbol.eq(code) & seats.type.eq(kind) & seats.side.eq(side) & seats["rank"].eq(rank)
        ]
        key = dict(side=side, rank=rank, type=kind, code=code)
        check(source, "rank_row_count", len(hit), 1, **key)
        if len(hit) == 1:
            r = hit.iloc[0]
            check(source, "agency", r.agency, agency, **key)
            for col, expected in (("b_value", buy), ("s_value", sell)):
                if expected is not None:
                    check(source, col, num(r[col]), num(expected), **key)

    sh = sources["sh"][1]["pageHelp"]["data"]
    if len(sh) != 10 or not all(
        r["tradeDate"] == "20250102" and r["secCode"] == "600191" and r["refType"] == "1" for r in sh
    ):
        raise ValueError("invalid_sh_disclosure")
    sr = sh[0]
    (event,) = events[events.symbol.eq("600191.SH") & events.type.eq("G0C20")].to_dict("records")
    for field, key in (
        ("start_date", "abnormalStart"),
        ("end_date", "abnormalEnd"),
        ("volume", "secTxVolume"),
        ("amount", "secTxAmount"),
    ):
        check("sh", field, num(event[field]), num(sr[key]))
    check("sh", "deviation_percent", num(event["deviation"]) * 100, num(sr["secValue"]))
    for r in sh:
        side = {"B": "buy", "S": "sell"}[r["bsType"]]
        kwargs = {"buy" if side == "buy" else "sell": r["branchTxAmt"]}
        seat("sh", "600191.SH", "G0C20", side, r["branchRank"], r["branchName"], **kwargs)
    sz = sources["sz"][1][0]["data"]
    if len(sz) != 2 or any(r["dqrq"] != DAY or r["zqdm"] != "001314" for r in sz):
        raise ValueError("invalid_sz_event_list")
    for sample, kind, column in (("sz_change", "G0007", "deviation"), ("sz_turn", "T0020", "turnover")):
        header, detail = sources[sample][1]
        (head,) = header["data"]
        match = next(r for r in sz if r["plyy"] == head["plyy"])
        if (
            head["dqrq"] != DAY
            or "001314" not in head["zqjc"]
            or SAMPLES[sample][2]["ZBDM"] not in match["bz"]
        ):
            raise ValueError("invalid_sz_disclosure")
        (event,) = events[events.symbol.eq("001314.SZ") & events.type.eq(kind)].to_dict("records")
        pct = re.search(r"([0-9.]+)%", head["plyy"])
        check(sample, column + "_percent", num(event[column]) * 100, num(pct.group(1)))
        check(sample, "amount", num(event["amount"]), num(head["cjje"]))
        check(sample, "volume", num(event["volume"]), num(head["cjsl"]))
        if len(detail["data"]) != 10:
            raise ValueError("missing_sz_seats")
        for r in detail["data"]:
            side = {"买": "buy", "卖": "sell"}[r["mmlb"][0]]
            seat(sample, "001314.SZ", kind, side, int(r["mmlb"][1:]), r["zsmc"], r["mrje"], r["mcje"])
    numeric = [c for c in checks if c["field"] in ("s_value", "b_value")]
    report = dict(
        day=DAY,
        official={k: i[0] for k, i in sources.items()},
        panda={k: i[0] for k, i in panda.items()},
        checks=checks,
        total=len(checks),
        equal=sum(c["equal"] for c in checks),
        agrees_at_display_precision=sum(c["agrees_at_display_precision"] for c in checks),
        seat_money_fields=len(numeric),
        seat_money_exact=sum(c["equal"] for c in numeric),
    )
    ref = write_object(settings, folder(settings) / "exchange_audit" / "versions", report)
    update_pointer(folder(settings) / "exchange_audit" / "latest.json", ref)
    return {k: v for k, v in report.items() if k not in ("checks", "official", "panda")} | {"ref": ref}
