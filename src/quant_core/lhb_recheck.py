"""复查空回、缺榜和空席位。点名回包原件独立保留，完整业务键才允许补入。"""

from collections import Counter, defaultdict

import pandas as pd

from .lhb_collect import folder, universe, verified_pilot
from .lhb_source import BATCH_SIZE, DETAIL, FIELDS, LIST, read_frame
from .infra.publication import write_object
from .infra.publication import PublicationReader

KEYS = {
    LIST: ["symbol", "date", "type", "reason", "start_date", "end_date"],
    DETAIL: ["symbol", "date", "type", "reason", "side", "rank", "agency"],
}


def merge_supplements(settings, db, base, ref, rec, extra):
    if not extra:
        return base, rec
    day = rec["params"]["start_date"]
    method = rec["method"]
    fields = list(FIELDS[method])
    full = base.astype(object).where(base.notna(), None).copy()
    full["__ordinal"] = range(len(full))
    full["__receipt"] = ref["sha256"]
    full["__observed"] = rec["observed_at"]
    keys = KEYS[method]

    def index_by_key(frame):
        groups = defaultdict(list)
        for index, values in enumerate(frame[keys].itertuples(index=False, name=None)):
            groups[values].append(index)
        return groups

    known = index_by_key(full)
    reader = PublicationReader(settings)
    batches, added, conflicts, wire_bytes = [full], 0, 0, rec["wire_bytes"]
    covered = set()
    for sub in extra:
        sc = reader.json(sub)
        if (
            sc["method"] != method
            or sc["params"].get("start_date") != day
            or sc["params"].get("end_date") != day
        ):
            raise ValueError("wrong_lhb_supplement")
        symbols = sc["params"].get("symbol") or []
        if not symbols or covered.intersection(symbols):
            raise ValueError("overlapping_lhb_supplements")
        covered.update(symbols)
        reader.file(sc["wire"])
        part = read_frame(settings, sc, db).astype(object)
        part = part.where(part.notna(), None)
        wire_bytes += sc["wire_bytes"]
        use = []
        for key, indices in index_by_key(part).items():
            if key not in known:
                use.extend(indices)
            else:
                before = Counter(full.iloc[known[key]][fields].itertuples(index=False, name=None))
                after = Counter(part.iloc[indices][fields].itertuples(index=False, name=None))
                conflicts += int(before != after)
        if use:
            ext = part.iloc[use].copy()
            ext["__ordinal"] = use
            ext["__receipt"] = sub["sha256"]
            ext["__observed"] = sc["observed_at"]
            batches.append(ext)
            added += len(ext)
    return pd.concat(batches, ignore_index=True), dict(
        rec, supplement_rows=added, supplement_conflicts=conflicts, rechecked=True, wire_bytes=wire_bytes
    )


def candidates(db, day, pool):
    events = db.execute("select stock_code,type,reason from lhb_events where trade_date=?", [day]).fetchall()
    seats = db.execute(
        "select stock_code,type,reason,row_kind from lhb_seats where trade_date=?", [day]
    ).fetchall()
    scope = set(pool)
    listed = set(events)
    detailed = {tuple(r[:3]) for r in seats if r[3] != "source_placeholder"}
    reported = {tuple(r[:3]) for r in seats}
    missing_list = {row[0] for row in reported - listed}
    missing_seats = {row[0] for row in listed - detailed}
    return {
        LIST: sorted((missing_list if events else scope) & scope),
        DETAIL: sorted((missing_seats if detailed else scope) & scope),
    }


def recheck(settings, frozen, collector):
    from .lhb_catalog import portable_catalog as catalog, publish_month

    reader = PublicationReader(settings)
    pilot = verified_pilot(settings)
    with catalog(settings) as db:
        snapshots = db.execute(
            "select month,manifest_path,manifest_sha256 from lhb_months order by month desc"
        ).fetchall()
    changed = 0
    for month, path, sha in snapshots:
        doc = reader.json(dict(path=path, sha256=sha))
        plan_for_day = {}
        with catalog(settings) as db:
            # Skip normal paired events without loading day universes or issuing network requests.
            gaps = {
                str(r[0])
                for r in db.execute(
                    """select trade_date from lhb_coverage where
                strftime(trade_date,'%Y-%m')=? and (state<>'received' or unmatched_rows>0)
                union select distinct e.trade_date from lhb_events e anti join lhb_seats s
                on e.trade_date=s.trade_date and e.event_id=s.event_id and s.row_kind<>'source_placeholder'
                where strftime(e.trade_date,'%Y-%m')=? and e.event_id is not null""",
                    [month, month],
                ).fetchall()
            }
            for day in sorted(gaps & set(frozen["days"]), reverse=True):
                spec = doc["days"][day]
                missing = candidates(db, day, universe(settings, db, day, spec["universe"]))
                plan_for_day[day] = (spec, missing)
        amended = {}
        for day, (spec, missing) in plan_for_day.items():
            supplements = dict(spec.get("supplements", {}))
            for method, codes in missing.items():
                if not codes or method in supplements:
                    continue
                refs = []
                for i in range(0, len(codes), BATCH_SIZE):
                    ref, _ = collector.get(method, day, codes[i : i + BATCH_SIZE])
                    refs.append(ref)
                supplements[method] = refs
            if supplements != spec.get("supplements", {}):
                amended[day] = dict(spec, supplements=supplements)
        if amended:
            ref = write_object(
                settings, folder(settings) / "rechecks" / month, dict(month=month, pilot=pilot, days=amended)
            )
            publish_month(settings, month, ref)
            changed += len(amended)
            print("rechecked", month, len(amended), flush=True)
    return changed
