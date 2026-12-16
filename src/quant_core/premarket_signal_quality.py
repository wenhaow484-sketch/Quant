"""Retrospective overlap only. Never alter or filter a signal using later evidence."""

from collections import Counter
import json
from pathlib import Path
import re

from . import minute_amount_bounds as bounds, minute_conflicts, minute_large_gaps_source as gaps
from . import premarket_capacity_sources as capacity, premarket_observations_archive as archive
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, update_pointer, write_object

KIND = "premarket_signal_quality_v1"
CLOCKS = {"filings_received_at", "disclosures_received_at", "finance_checked_at"}
FLAGS = dict(historical_only=True, executable=False, research_ready=False, orders=0, reranked=False)
SCOPES = ("all", "board_non_st", "candidates", "top_unique")


def _require(ok, reason):
    if not ok:
        raise ValueError("signal_quality_" + reason)


def _diff(db, a, b):
    """Only permit differences in named financial timestamps unused by the four price rankings."""
    if a == b:
        return {}

    def schema(path):
        return db.execute("describe select * from read_parquet(?,hive_partitioning=false)", [str(path)]).fetchall()

    names = schema(a)
    _require(names and schema(b) == names, "different_daily_schema")
    columns = [c[0] for c in names]
    _require("stock_code" in columns and all(re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]*", n) for n in columns),
             "daily_columns")
    measures = ",".join(f'count(*) filter(where a."{k}" is distinct from b."{k}")' for k in columns)
    counts = db.execute(f"""select {measures} from read_parquet(?,hive_partitioning=false) a
        full join read_parquet(?,hive_partitioning=false) b using(stock_code)""", [str(a), str(b)]).fetchall()[0]
    different = {k: n for k, n in zip(columns, counts, strict=True) if n}
    _require(set(different) <= CLOCKS, "different_daily_values")
    return different


def _group(frame):
    # 行数按证券日去重。没有通过的普通分钟不计入区间核对分母，不可当作零差异。
    active = frame.loc[frame.active.gt(0)]
    return dict(
        security_days=len(frame),
        price_conflicts=int(frame.conflict.sum()),
        plain_passed=int(frame.accepted.sum()),
        units_missing=int(frame.unknown.eq(240).sum()),
        active_sessions=len(active),
        rank_slots=int(frame.slots.sum()),
        sessions_over_yuan=int(active.over_yuan.gt(0).sum()),
        sessions_one_fen=int(active.one_fen.gt(0).sum()),
        sessions_one_percent=int(active.one_percent.gt(0).sum()),
        **{k: int(active[k].sum()) for k in ("active", "over_yuan", "one_fen", "one_percent")},
    )


def _overlap(db, panel, market, cover, source, day, expected):
    # 所有原始候选都保留，按信号当日代码匹配。量额仅针对同版、同一身份、可验证的普通分钟。
    df = db.execute("""
        with g as (
            select stock_code, security_id, count(*) n, count(*) filter(where unverified) as unknown,
              count(*) filter(where shares>0) as active,
              count(*) filter(where shares>0 and abs(delta)>100) over_yuan,
              count(*) filter(where shares>0 and abs(delta)>=shares) one_fen,
              count(*) filter(where shares>0 and abs(delta::hugeint)*100 >=
                   (case when delta<0 then lo else hi end)::hugeint*shares) one_percent
            from checks group by stock_code,security_id),
        c as (select * from read_parquet(?,hive_partitioning=false)),
        x as (select * from read_parquet(?,hive_partitioning=false) where trade_date=?),
        d as (select * from read_parquet(?,hive_partitioning=false))
        select x.stock_code,x.allowed_board,d.is_st,x.eligible,x.trade_admitted,
               (p.status='accepted') accepted, (p.status=any(?) or t.status=any(?)) as conflict,
               (p.status is not null and t.status is not null
                and d.trade_date=? and d.close is not distinct from p.ref_close
                and d.is_suspended is not distinct from p.is_suspended
                and p.security_id is not distinct from t.security_id
                and p.version=? and t.version=? and p.trade_date=? and t.trade_date=?
                and (p.status='accepted')=(g.n is not null)
                and (g.n is null or (g.n=240 and g.unknown in (0,240)))) is true as valid,
               g.unknown,g.active,g.over_yuan,g.one_fen,g.one_percent
        from x join d using(stock_code)
        join c p on p.stock_code=x.stock_code and p.adjustment='plain'
        join c t on t.stock_code=x.stock_code and t.adjustment='post'
        left join g on g.stock_code=x.stock_code and g.security_id=p.security_id
    """, [str(cover), str(panel), day, str(market), sorted(minute_conflicts.CONFLICTS),
          sorted(minute_conflicts.CONFLICTS), day, source["version"], source["version"], day, day]).df()
    _require(len(df) == expected and df.stock_code.nunique() == expected and df.valid.all()
             and not df[["is_st", "eligible", "allowed_board", "trade_admitted", "conflict", "accepted"]]
             .isna().any().any() and not df.trade_admitted.any(), "incomplete_link_" + day)
    return df


def _summaries(df, slots, candidates):
    appearances = Counter(item["stock_code"] for item in slots)
    df["slots"] = [appearances[c] for c in df.stock_code]
    permitted = df.allowed_board & ~df.is_st
    _require(len(slots) == 24 and int(df.slots.sum()) == 24
             and int(df.eligible.sum()) == candidates and permitted[df.eligible].all()
             and df.eligible[df.slots.gt(0)].all(), "unexpected_candidate")
    return {k: _group(v) for k, v in zip(
        SCOPES, (df, df[permitted], df[df.eligible], df[df.slots.gt(0)]), strict=True)}


def _one(reader, db, row, part, panel, audit):
    day = row["day"]
    record = reader.json(part["receipt"])
    src = record["source"]
    manifest = reader.json(src["source"])
    minute_day = manifest["inputs"]["source"]["daily"]
    current = row["previous_quotes"]
    closed = audit["days"][day].get("minute_bars")
    _require(src["day"] == part["name"] == day == manifest["trade_date"]
             and src["version"] == manifest["version"] == fingerprint(manifest["inputs"])
             and src["file"] == manifest["files"]["plain"] and row["rows"] == manifest["statistics"]["plain"]["expected"]
             and (closed is None or closed["ref"] == src["source"]), "minute_reference")
    changes = _diff(db, reader.file(minute_day), reader.file(current))
    stats = bounds._measure(db, reader.file(src["file"]), src)
    _require(stats == record["stats"] == part["stats"], "ledger_count")
    bounds._compare(db, reader.file(record["data"]))
    df = _overlap(db, panel, reader.file(current), reader.file(manifest["files"]["coverage"]),
                  src, day, row["rows"])
    groups = _summaries(df, row["top"], row["historical_candidates"])
    all_rows = groups["all"]
    _require(all_rows["plain_passed"] == stats["sessions"] and all_rows["active"] == stats["active"]
             and all_rows["units_missing"] == stats["sessions_unknown"]
             and all_rows["over_yuan"] == stats["over_yuan"], "inconsistent_denominators")
    return dict(day=day, target=row["target"], daily=current, minute_day=minute_day, bounds=part["receipt"],
                daily_fields_changed=changes, has_close_minute_check=closed is not None, groups=groups)


def _totals(days):
    return {scope: {k: sum(row["groups"][scope][k] for row in days) for k in days[0]["groups"][scope]}
            for scope in SCOPES}


def _sources():
    return dict(study=capacity.STUDY, bounds=gaps.PARENT,
                rules={Path(p).name: sha256(p) for p in (
                    __file__, capacity.__file__, archive.__file__, bounds.__file__, minute_conflicts.__file__
                ) if p})


def _compute(settings):
    sources = _sources()
    inputs = archive.OriginalInputs(settings)
    reader = inputs.reader
    rows, lineage, _, audit = capacity.frozen(inputs)
    panel = reader.file(lineage["panel"])
    original = reader.json(sources["bounds"])
    _require(original["parts"][-1]["name"] == "supplement"
             and all(original[k] is v for k, v in bounds.FLAGS.items()), "scope")
    parts = {p["name"]: p for p in original["parts"][:-1]}
    _require(len(parts) == original["days"] and len(rows) == 22, "days")
    with memory_database(threads=2, memory_limit="1024MB") as db:
        days = [_one(reader, db, row, parts[row["day"]], panel, audit) for row in rows]
    reader.confirm_unchanged()
    _require(_sources() == sources, "program_changed")
    return dict(kind=KIND, sources=sources, days=days, totals=_totals(days), **FLAGS)


def _brief(report, ref):
    return dict(kind=KIND, receipt=ref, first=report["days"][0]["day"], days=len(report["days"]),
                latest=report["days"][-1],
                totals=report["totals"], different_daily_refs=sum(
                    x["daily"] != x["minute_day"] for x in report["days"]), **FLAGS)


def _read(settings, ref):
    _require(re.fullmatch("[0-9a-f]{64}", ref["sha256"]) and
             ref["path"] == f"reports/{KIND}/releases/{ref['sha256']}.json", "report_path")
    doc = PublicationReader(settings).json(ref)
    _require(doc["kind"] == KIND and doc["sources"] == _sources() and len(doc["days"]) == 22
             and doc["totals"] == _totals(doc["days"])
             and all(type(doc[k]) is type(v) and doc[k] == v for k, v in FLAGS.items()),
             "stale_release")
    return doc


def status(settings):
    pointer = settings.reports / KIND / "current.json"
    if not pointer.exists():
        return None
    ref = json.loads(pointer.read_bytes())
    return _brief(_read(settings, ref), ref)


def run(settings, *, write=False, receipt_sha256=None):
    _require(type(write) is bool and not (write and receipt_sha256 is not None), "mode")
    if receipt_sha256 is not None:
        ref = dict(path=f"reports/{KIND}/releases/{receipt_sha256}.json", sha256=receipt_sha256)
        doc = _read(settings, ref)
        _require(doc == _compute(settings), "replay")
        return _brief(doc, ref)
    if not write:
        return _brief(_compute(settings), None)
    root = settings.reports / KIND
    with exclusive_file_lock(root / "writer.lock"):
        doc = _compute(settings)
        ref = write_object(settings, root / "releases", doc)
        _require(_read(settings, ref) == doc, "readback")
        update_pointer(root / "current.json", ref)
        return status(settings)
