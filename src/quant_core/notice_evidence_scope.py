"""A fixed offline sample. Only the exact single-code requests reconstructed here are permitted."""

import json
from datetime import date, datetime, timedelta, timezone

from . import closing_update
from .config import PROJECT_ROOT
from .infra.database import memory_database
from .infra.hashing import fingerprint
from .infra.publication import PublicationReader

KIND = "notice_evidence_v1"
CLOSE = "0ac068850cf8789398f8617f10387a63523e5ed5f896d4e37763476bf035ce03"
WIDE = "edfa52018b5dc434b5c16ad3123a4e38650e5a2c71a5c1439e2b5e935841d5d0"
FINANCE = (("002481.SZ", "1225651837"), ("688017.SH", "1225653400"), ("688338.SH", "1225652906"))
EVENTS = (
    ("11-03", "11-04", "000972.SZ", True),
    ("11-05", "11-06", "300237.SZ", False),
    ("11-10", "11-11", "688053.SH", False),
    ("11-20", "11-23", "000892.SZ", True),
    ("11-20", "11-23", "002122.SZ", False),
    ("11-20", "11-23", "002872.SZ", False),
    ("11-23", "11-24", "300500.SZ", True),
    ("11-25", "11-26", "000820.SZ", True),
    ("11-25", "11-26", "300670.SZ", True),
    ("11-25", "11-26", "603595.SH", False),
    ("11-27", "11-30", "600381.SH", False),
    ("12-01", "12-02", "300366.SZ", False),
    ("12-01", "12-02", "300663.SZ", True),
    ("12-02", "12-03", "000698.SZ", False),
    ("12-03", "12-04", "000877.SZ", True),
    ("12-08", "12-09", "603778.SH", True),
    ("12-11", "12-14", "688130.SH", True),
)
FIELDS = ("reportDate", "thscode", "secName", "ctime", "reportTitle", "seq")
ENDPOINT = "report_query"
STAGES = ("csmar", "st")
CAP = 20


def require(condition, reason):
    if not condition:
        raise ValueError("notice_" + reason)


def query(index):
    require(type(index) is int and 0 <= index < CAP, "request_index")
    if index < len(FINANCE):
        code = FINANCE[index][0]
        first = last = "2026-11-03"
    else:
        prior, current, code, _ = EVENTS[index - len(FINANCE)]
        first = (date.fromisoformat("2026-" + prior) - timedelta(days=1)).isoformat()
        last = "2026-" + current
    return dict(codes=code, beginrDate=first, endrDate=last, outputpara=",".join(k + ":Y" for k in FIELDS))


def _financial(db, reader, ref):
    wide = reader.json(ref)
    require(wide["status"] == "complete" and ref["sha256"] == WIDE, "csmar_binding")
    files = [str(reader.file(p["parquet"])) for p in wide["parts"]["AEC_FinResAnn"].values()]
    rows = db.execute(
        """select Symbol,DeclareDate,AnnouncementID,Title,CorrectionType
                from read_parquet(?,hive_partitioning=false)
                where try_cast(DeclareDate as DATE) between DATE '2026-11-01' and DATE '2026-11-06'
                order by Symbol,AnnouncementID""",
        [files],
    ).fetchall()
    require(
        [(r[0], r[1], r[2]) for r in rows] == [(c[:6], "2026-11-03", key) for c, key in FINANCE],
        "financial_cases",
    )
    return [
        dict(stage="csmar", announcement_id=key, declared=d, title=title, correction_type=flag)
        for _, d, key, title, flag in rows
    ]


def _changes(settings, db, reader, ref):
    close = reader.json(ref)
    dates = sorted(close["days"])
    require(
        close["kind"] == closing_update.KIND
        and close["as_of"] == dates[-1] == "2026-12-15"
        and len(dates) == 32
        and dates[0] == "2026-11-02",
        "closing_range",
    )
    inputs = []
    seed = None
    for d in dates:
        item = close["days"][d]
        src = reader.json(item["source"])
        seed = seed or src["calendar"]
        require(src["trade_date"] == d and seed == src["calendar"], "daily_source")
        path = str(reader.file(item["data"]))
        counts = db.execute(
            """select count(*),count(distinct stock_code),count(is_st),count(st_observed_at),
            count(*) filter(where trade_date=? and identity_warning=false)
            from read_parquet(?,hive_partitioning=false)""",
            [d, path],
        ).fetchone()
        require(set(counts) == {item["summary"]["securities"]}, "daily_coverage")
        inputs.append(path)
    reader.calendar(seed)
    days, used = closing_update._calendar(settings, seed, 2026, False)
    sessions = [d.date().isoformat() for d in days if dates[0] <= d.date().isoformat() <= dates[-1]]
    require(dates == sessions and used == seed, "calendar")
    rows = db.execute(
        """with previous as (
        select trade_date::date d,stock_code c,is_st flag,st_observed_at stamp,
               lag(trade_date::date) over w prior_day,lag(is_st) over w old,
               lag(st_observed_at) over w prior_stamp
        from read_parquet(?,hive_partitioning=false) window w as (partition by stock_code order by trade_date))
        select prior_day,d,c,flag,epoch_us(prior_stamp),epoch_us(stamp) from previous where old!=flag order by d,c""",
        [inputs],
    ).fetchall()
    paired = [r for r in rows if dates.index(r[1].isoformat()) == 1 + dates.index(r[0].isoformat())]
    require(
        tuple((a.strftime("%m-%d"), b.strftime("%m-%d"), c, flag) for a, b, c, flag, _, _ in paired)
        == EVENTS,
        "st_cases",
    )
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return [
        dict(
            stage="st",
            prior_date=a.isoformat(),
            observed_date=b.isoformat(),
            prior_st=not flag,
            observed_st=flag,
            prior_observed_at=(epoch + timedelta(microseconds=t0)).isoformat(),
            observed_at=(epoch + timedelta(microseconds=t1)).isoformat(),
        )
        for a, b, _, flag, t0, t1 in paired
    ]


def load(settings):
    reader = PublicationReader(settings)
    wide = json.loads((PROJECT_ROOT / "config/csmar_indicator_release_v1.json").read_bytes())["wide"]
    close = dict(path=f"reports/{closing_update.KIND}/releases/{CLOSE}.json", sha256=CLOSE)
    with memory_database() as db:
        cases = _financial(db, reader, wide) + _changes(settings, db, reader, close)
    reader.confirm_unchanged()
    for i, case in enumerate(cases):
        case.update(index=i, query=query(i))
    require(len(cases) == len({fingerprint(c["query"]) for c in cases}) == CAP, "case_count")
    return dict(csmar_wide=wide, closing=close, endpoint=ENDPOINT, cases=cases)
