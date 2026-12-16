"""Historical minute checks shared by the independent backfill reader and its full replay."""

from collections import Counter

from . import collection_checks, minute_amount_bounds as bounds, minute_conflicts as conflicts
from . import minute_opening, minute_quality, minute_readback, minute_source
from .infra.artifacts import file_reference, json_new
from .infra.hashing import fingerprint
from .infra.publication import PublicationReader
from .minute_release_policy import valid_checkpoint


def _check(ok, issue, day):
    if not ok:
        raise ValueError("minute_history_" + issue + ":" + day)


def _raw(db, reader, obj, roster):
    """Verify every receipt and wire. The comparison source may include other dates of that month."""
    inputs, day = obj["inputs"], obj["trade_date"]
    codes = Counter(roster.stock_code)
    lengths = {}
    for adj, method in {**minute_source.METHODS, "daily_post": minute_source.DAILY_POST}.items():
        daily = adj == "daily_post"
        refs = inputs[adj] if daily else inputs["raw"][adj]
        requests: Counter[str] = Counter()
        rows = 0
        for ref in refs:
            receipt = reader.json(ref)
            params = receipt["params"]
            _check(daily or params["start_date"] == params["end_date"] == day.replace("-", ""),
                   "request_dates", day)
            # An empty selection still checks request, row count, symbol membership, date and file hashes.
            conflicts._read_batch(db, reader, obj, ref, receipt, method, set())
            requests.update(params["symbol"])
            rows += receipt["rows"]
        if daily:
            _check(all(requests[c] == 1 for c in codes), "daily_request_scope", day)
        else:
            stats = obj["statistics"][adj]
            _check(requests == codes and not inputs["failed"][adj] and rows == stats["raw_rows"]
                   and stats["unmatched_rows"] == 0, "request_scope", day)
        lengths[adj] = len(refs)
    return lengths


def _identity(db, reader, obj, roster):
    day = obj["trade_date"]
    coverage = str(reader.file(obj["files"]["coverage"]))
    db.register("history_roster", roster)
    try:
        # 覆盖表对每只股票应有两个口径。冲突、身份不明和停牌也必须在分母中。
        bad = db.execute("""
            with expected as (
                select stock_code, security_id, is_suspended, identity_warning, adjustment
                from history_roster cross join (values ('plain'), ('post')) t(adjustment))
            select count(*) from expected e full join read_parquet(?,hive_partitioning=false) q
                using (stock_code,adjustment)
            where e.stock_code is null or q.stock_code is null
              or e.security_id is distinct from q.security_id
              or e.is_suspended is distinct from q.is_suspended
              or e.identity_warning is distinct from q.identity_warning""", [coverage]).fetchall()[0][0]
        _check(not bad, "coverage_roster", day)
    finally:
        db.unregister("history_roster")
    minute_readback.verify_files(db, reader, obj)
    clock = minute_opening.session(day).to_pydatetime().tolist()
    for adj in minute_source.METHODS:
        # verify_files 已按证券核对 240 个不同时间。另验时段、代码及逐根标准量额的出处。
        bad = db.execute("""
            with allowed as (select unnest(?::timestamp[]) bar_time),
            q as (select * from read_parquet(?,hive_partitioning=false)
                  where adjustment=? and status='accepted')
            select count(*) from read_parquet(?,hive_partitioning=false) b
            left join allowed t on b.bar_time=t.bar_time
            left join q on b.security_id=q.security_id and b.stock_code=q.stock_code
            where t.bar_time is null or q.stock_code is null
              or b.trade_date is distinct from q.trade_date or b.version is distinct from q.version
              or b.adjustment is distinct from q.adjustment or b.frequency is distinct from q.frequency
              or b.volume_shares is distinct from (case when q.shares_verified then b.volume_native end)
              or b.amount_cny is distinct from (case when q.cny_verified then b.amount_native end)
        """, [clock, coverage, adj, str(reader.file(obj["files"][adj]))]).fetchall()[0][0]
        _check(not bad, "clock_or_key_" + adj, day)


def _replay(db, reader, obj, roster):
    """Rebuild acceptance from the frozen requests in memory. Compare each native output field."""
    day, inputs = obj["trade_date"], obj["inputs"]
    settings = reader.settings
    db.register("day_ref", roster)
    daily = minute_quality.receipt_files(settings, inputs["daily_post"], minute_source.DAILY_POST)
    minute_quality.load_comparison(db, daily, day)
    for adj, method in minute_source.METHODS.items():
        files = minute_quality.receipt_files(settings, inputs["raw"][adj], method)
        minute_quality.read_bars(db, files, day)
        minute_quality.measure(db, day, adj, inputs["failed"][adj], files.attrs["invalid_codes"])
        # 原始成交金额聚合的尾数可能受求和次序影响。逐根比原值，逐股比实际验收决定。
        fields = ("security_id", "status", "is_suspended", "identity_warning", "units_verified",
                  "shares_verified", "cny_verified", "n", "n_times", "ref_open", "ref_high", "ref_low",
                  "ref_close", "m_open", "m_high", "m_low", "m_close", "day_shares", "day_cny")
        differs = " or ".join(f"c.{k} is distinct from q.{k}" for k in fields)
        bad = db.execute(f"""
            with q as (select * from read_parquet(?,hive_partitioning=false) where adjustment=?)
            select count(*) from checked c full join q using(stock_code)
            where c.stock_code is null or q.stock_code is null or {differs}
        """, [str(reader.file(obj["files"]["coverage"])), adj]).fetchall()[0][0]
        _check(not bad, "acceptance_replay_" + adj, day)
        bad = db.execute("""
            with src as (
                select b.* from bars b join checked c using(stock_code) where c.status='accepted')
            select count(*) from src s full join read_parquet(?,hive_partitioning=false) p
            using(stock_code,bar_time)
            where s.stock_code is null or p.stock_code is null
               or s.open is distinct from p.open or s.high is distinct from p.high
               or s.low is distinct from p.low or s.close is distinct from p.close
               or s.volume_native is distinct from p.volume_native
               or s.amount_native is distinct from p.amount_native
               or s.num_trades is distinct from p.num_trades
        """, [str(reader.file(obj["files"][adj]))]).fetchall()[0][0]
        _check(not bad, "native_replay_" + adj, day)


def _amounts(settings, db, reader, obj, part, path, version, write):
    day, stats = part["day"], obj["statistics"]["plain"]
    _check(stats["rows"] > 0 and stats["shares_verified"] == stats["cny_verified"], "partial_units", day)
    source = dict(name=day, day=day, source=part["ref"], version=obj["version"],
                  file=obj["files"]["plain"], rows=stats["rows"],
                  unknown=240 * (stats["securities"] - stats["shares_verified"]))
    item = bounds._one(settings, db, path, source, version, write)
    data = reader.file(reader.json(item["receipt"])["data"])
    collection_checks._validate_stats(item["stats"])
    if item["stats"]["ledger_rows"]:
        counts = collection_checks._distance(db, data, source, item["stats"])
    else:
        # DuckDB countif on an empty differences table returns NULL. Its empty length was already verified.
        counts = dict.fromkeys(("one_fen", "tenth_percent", "one_percent", "one_percent_100_shares",
                                "one_percent_small_amount", "million_yuan"), 0)
    return item | dict(distances=counts)


def measure(settings, db, root, context, part, checkpoint, source, files, witnesses, *, write):
    day = part["day"]
    reader = PublicationReader(settings)
    obj, saved = reader.json(part["ref"]), reader.json(checkpoint)
    _check(all(obj["files"][k]["path"] == v for k, v in files.items()), "catalog_files", day)
    _check(valid_checkpoint(saved, obj) and saved["plan"] == context["plan"]
           and saved["publication"] == part["ref"] and not saved["daily_comparison_failed"]
           and obj["inputs"]["source"] == source and source["kind"] == "history"
           and "opening_review" not in obj["inputs"], "checkpoint", day)
    reader.file(source["identity"])
    reader.file(source["daily"])
    roster = minute_source.day_reference(settings, day, source)
    evidence = conflicts._measure_day(settings, db, reader, part)
    receipts = _raw(db, reader, obj, roster)
    _identity(db, reader, obj, roster)
    _replay(db, reader, obj, roster)
    inputs = dict(context=context, day=day, manifest=part["ref"], checkpoint=checkpoint)
    version = fingerprint(inputs)
    directory = root / "days" / version
    amounts = _amounts(settings, db, reader, obj, part, directory, version, write)
    totals = conflicts._summary([part], evidence["rows"])
    value = dict(inputs=inputs, version=version, evidence=evidence, receipts=receipts,
                 prices=totals, amounts=amounts, **bounds.FLAGS)
    path = directory / "review.json"
    if write and not path.exists():
        json_new(path, value, before_publish=reader.confirm_unchanged)
    ref = file_reference(settings, path)
    _check(reader.json(ref) == value, "readback", day)
    for location, pin in reader.inputs.items():
        _check(witnesses.inputs.setdefault(location, pin) == pin, "conflicting_reference", day)
    return dict(day=day, receipt=ref, amounts=amounts, receipts=receipts), evidence["rows"]
