"""Bind historical cross-checks to each other when the operator explicitly publishes a monitor version."""

from .infra.database import memory_database
from .infra.hashing import fingerprint


def _require(ok):
    if not ok:
        raise ValueError("invalid_monitoring_check")


def _files(reader, report, names, directory):
    _require(report["historical_only"] is True and report["research_ready"] is False
             and report["replaces_minutes"] is False and set(report["files"]) == set(names))
    payload = {k: v for k, v in report.items() if k != "payload_sha256"}
    _require(fingerprint(payload) == report["payload_sha256"])
    paths = {}
    for name, ref in report["files"].items():
        path = reader.file(ref)
        if path != directory / (name + "-" + ref["sha256"] + ".parquet"):
            raise ValueError("monitoring_wrong_file_path")
        paths[name] = str(path)
    return paths


def _intraday_parent(reader, inp):
    intraday = reader.json(inp["intraday"])
    resolution = reader.json(inp["resolution"])
    _require(intraday["source"] == inp["resolution"] and resolution["version"] == inp["resolution_version"]
             and intraday["complete"] is True and intraday["research_ready"] is False)
    return intraday, resolution


def matched(reader, obj, folder):
    files = _files(reader, obj, {"coverage", "differences", "plain"}, folder)
    inp = obj["inputs"]
    parent, resolution = _intraday_parent(reader, inp)
    summary = obj["summary"]
    with memory_database() as db:
        def rows(sql, key):
            return db.execute(sql.format(src="read_parquet(?,hive_partitioning=false)"), [files[key]]).fetchall()

        actual = dict(rows("select decision,count(*) from {src} group by decision", "coverage"))
        plain = rows("""select count(*), countif(has_trade), countif(leading_empty), min(version), max(version),
                                countif((research_ready=false and replaces_minutes=false) is not true)
                       from {src}""", "plain")[0]
        differences = rows("select count(*) from {src}", "differences")[0][0]
    _require(obj["executable"] is False and inp["contract"] == "minute-matched-ordinary-v1"
             and inp["comparison_summary"] == parent["summary"]
             and actual == summary["decisions"] and not summary["overlap"]
             and actual["matched"] == parent["summary"]["new"]["matching_sessions"]
             and summary["rows"] == actual["matched"] * 240
             and plain == (summary["rows"], summary["active"], summary["leading_empty"],
                           obj["version"], obj["version"], 0)
             and summary["different_minutes"] == differences)
    return dict(parent=inp["intraday"], through=resolution["through"], **{
        k: summary[k] for k in ("days", "rows", "active", "leading_empty", "later_empty", "decisions")})


def dayreview(reader, obj, folder):
    files = _files(reader, obj, {"coverage", "observations", "snapshots"}, folder)
    inp, stats = obj["inputs"], obj["summary"]
    _, resolution = _intraday_parent(reader, inp)
    cases = stats["cases"]
    active = sum(c["active_minutes"] for c in cases)
    _require(inp["contract"] == "minute-day-evidence-v1" and obj["strict_close_unchanged"] is True
             and obj["minute_eligible"] is False and obj["execution_eligible"] is False
             and obj["trade_date"] == resolution["through"] and stats["eligible_minutes"] == 0
             and len({r["stock_code"] for r in cases}) == len(cases) == len(inp["snapshots"]) == 2
             and all(r["eligible_minutes"] == 0 and r["minutes"] == 240 for r in cases)
             and stats["rows"]["observations"] == 480)
    for snap, case in zip(inp["snapshots"], cases, strict=True):
        report = reader.json(snap["report"])
        _require(reader.json(snap["confirmed"]) == snap["report"] and report["source"] == inp["intraday"]
                 and report["request"]["code"] == case["stock_code"] and report["reply"] == snap["reply"]
                 and report["stop"] is False)
        reader.file(snap["reply"])
    with memory_database() as db:
        counts = {key: db.execute("select count(*) from read_parquet(?,hive_partitioning=false)",
                                  [value]).fetchone()[0] for key, value in files.items()}
    _require(counts == stats["rows"])
    return dict(parent=inp["intraday"], through=obj["trade_date"], active=active, rows=counts["observations"],
                snapshots=counts["snapshots"], eligible=stats["eligible_minutes"],
                panda=sum(c["panda_outside_over_one_yuan"] for c in cases),
                ifind=sum(c["ifind_outside_over_one_yuan"] for c in cases))


def _validate_stats(stats):
    _require(all(type(v) is int and v >= 0 for k, v in stats.items() if k != "max_gap_fen")
             and stats["total"] == stats["sessions"] * 240
             and stats["sessions_unknown"] * 240 == stats["unknown_units"]
             and stats["ledger_rows"] == stats["differences"] + stats["unknown_units"] <= stats["total"]
             and stats["below"] + stats["above"] == stats["over_yuan"] <= stats["differences"]
             and stats["flat"] <= stats["over_yuan"] <= stats["active"] <= stats["total"] - stats["unknown_units"]
             and stats["sessions_over_yuan"] <= stats["sessions_active"] <= stats["sessions"] - stats["sessions_unknown"]
             and stats["invalid"] == stats["incomplete"] == 0)


def _distance(db, path, src, stats):
    # Integer comparisons preserve exact threshold equality and never divide by zero.
    out = db.execute("""
        with ledger as (
            select *, abs(delta_fen::hugeint) as gap,
                   (case when delta_fen<0 then low_fen else high_fen end)::hugeint * shares as edge,
                   case when shares is null then amount_fen is null and delta_fen is null
                                               and reason='units_unverified'
                        when shares=0 then amount_fen>0 and amount_fen=delta_fen and reason='money_without_shares'
                        else shares>0 and low_fen>0 and high_fen>=low_fen and amount_fen>=0
                            and edge + delta_fen = amount_fen
                            and ((delta_fen<0 and reason='below_low') or (delta_fen>0 and reason='above_high'))
                   end as valid
            from read_parquet(?, hive_partitioning=false)
        )
        select count(*) ledger_rows, countif(shares is null) unknown_units,
               countif(shares>0 and gap>100) over_yuan, countif(shares>0 and gap>=shares) one_fen,
               countif(shares>0 and gap*1000>=edge) tenth_percent,
               countif(shares>0 and gap*100>=edge) one_percent,
               countif(shares>=100 and gap*100>=edge) one_percent_100_shares,
               countif(shares>0 and gap*100>=edge and gap<=100) one_percent_small_amount,
               countif(shares>0 and gap>=100000000) million_yuan,
               countif((valid and version=? and trade_date=bar_time::date
                        and (? is null or trade_date=cast(? as date))) is not true) invalid
        from ledger""", [str(path), src["version"], src["day"], src["day"]])
    row = dict(zip((d[0] for d in out.description), out.fetchone(), strict=True))
    _require(all(row.pop(k) == stats[k] for k in ("ledger_rows", "unknown_units", "over_yuan", "invalid"))
             and row["one_percent_100_shares"] <= row["one_percent"] <= row["tenth_percent"] <= stats["active"]
             and row["one_fen"] <= stats["active"])
    return row


def _distances(files):
    with memory_database(threads=2, memory_limit="768MB") as db:
        rows = [_distance(db, path, src, stats) for path, src, stats in files]
    return dict(plain={k: sum(r[k] for r in rows[:-1]) for k in rows[0]}, latest=rows[-2], supplement=rows[-1])


def bounds(reader, obj, folder):
    from . import minute_amount_bounds as audit

    inp, parts, summary = obj["inputs"], obj["parts"], obj["summary"]
    base = {k: v for k, v in obj.items() if k != "payload_sha256"}
    _require(all(obj[k] is v for k, v in audit.FLAGS.items())
             and fingerprint(base) == obj["payload_sha256"] and inp["contract"] == audit.CONTRACT
             and len(parts) == obj["days"] + 1 and obj["days"] > 0 and parts[-1]["name"] == "supplement")
    anchor = reader.json(inp["anchor"])
    _require([p["name"] for p in parts[:-1]] == [d["day"] for d in anchor["days"]]
             and (anchor["start"], anchor["through"]) == (obj["start"], obj["through"]))
    sources, files = [], []
    for part in parts:
        _validate_stats(part["stats"])
        item = reader.json(part["receipt"])
        src = item["source"]
        sources.append(src)
        files.append((reader.file(item["data"]), src, item["stats"]))
        expected = folder / part["name"]
        _require(reader.file(part["receipt"]) == expected / "check.json"
                 and files[-1][0] == expected / ("diff-" + item["data"]["sha256"] + ".parquet")
                 and src["name"] == part["name"] and item["version"] == obj["version"]
                 and all(item[k] is v for k, v in audit.FLAGS.items()) and item["stats"] == part["stats"]
                 and src["rows"] == item["stats"]["total"] and src["unknown"] == item["stats"]["unknown_units"])
    _require(fingerprint(sources) == inp["source_hash"] and sources[-1]["source"] == inp["supplement"]
             and [p["source"] for p in sources[:-1]] == [d["source"] for d in anchor["days"]]
             and obj["plain_rows"] == summary["plain"]["total"]
             and obj["separate_rows"] == summary["supplement"]["total"]
             and summary == dict(plain=audit._aggregate(parts[:-1]), latest=parts[-2]["stats"],
                                 supplement=parts[-1]["stats"]))
    return dict(parent=inp["supplement"], through=obj["through"], start=obj["start"], days=obj["days"],
                source_hash=inp["source_hash"], distances=_distances(files), **summary)


def units(reader, obj, ref):
    from . import minute_unit_review as audit

    inp, stats = obj["inputs"], obj["summary"]
    _require(obj["status"] == "processed" and obj["complete"] is True and obj["reason"] is None
             and inp["contract"] == audit.CONTRACT and inp["scope"] == audit.source.DAYS
             and all(obj[k] is v for k, v in audit.source.FLAGS.items()))
    result = audit.verify(reader.settings, ref["sha256"])
    _require(result["status"] == "verified" and result["receipt"] == ref and result["complete"] is True
             and result["pilot"] == "passed" and result["remaining_tasks"] == 0 and result["summary"] == stats
             and stats["security_days"] == sum(inp["scope"].values()) == stats["full_evidence"]
             and stats["admitted_sessions"] == 0
             and {k: v["security_days"] for k, v in stats["by_day"].items()} == inp["scope"])
    for proof in obj["comparisons"]:
        reader.file(proof)
    return dict(parent=inp["witness"], through=max(inp["scope"]), source_hash=inp["scope_sha256"],
                **{k: stats[k] for k in ("security_days", "counts_equal_plain", "counts_equal_post",
                                         "independent_daily_equal", "admitted_sessions", "matches_final_amount")})


def extremes(reader, obj, ref):
    from . import minute_large_gaps as audit

    replay = audit.verify(reader.settings, ref["sha256"])
    summary = obj["summary"]
    _require(replay["status"] == "verified" and replay["receipt"] == ref
             and replay["original_status"] == "processed" and replay["summary"] == summary
             and summary["cases"] == summary["external"] == 17 and summary["days"] == 12
             and summary["in_continuous"] <= summary["in_three"] <= summary["in_display"] <= summary["cases"]
             and summary["million"] <= summary["over_yuan"] <= summary["active"] <= summary["external"]
             and obj["inputs"]["parent"] == audit.source.PARENT
             and summary["admitted"] == 0 and summary["shifts_applied"] is False)
    for record in obj["rows"]:
        reader.file(record["receipt"])
    return dict(parent=obj["inputs"]["parent"], **summary)


def capacity(reader, obj, ref):
    from . import premarket_capacity as audit

    lineage = obj["lineage"]
    report = reader.json(lineage["study"])
    reader.file(lineage["registration"])
    reader.file(lineage["panel"])
    tally = obj["summary"]
    rows, protocol = obj["days"], obj["protocol"]
    slots = tally["all_slots"]
    _require(obj["kind"] == audit.KIND and obj["programs"] == audit._programs()
             and lineage["study"] == audit.source.STUDY and report["version"] == lineage["version"]
             and report["inputs"]["registration"] == lineage["registration"]
             and report["inputs"]["candidates"] == lineage["panel"] and protocol == audit._protocol()
             and tally == audit._summary(rows, protocol)
             and tally["dates"] == len(rows) == len({r["target"] for r in rows})
             and tally["slots"] == tally["dates"] * 24 == slots["elapsed"] + slots["pending"]
             and not any(tally[k] for k in ("orders", "admitted", "usable_signals", "research_ready", "executable",
                                             "prospective", "performance_evaluated"))
             and not slots["admitted"] and audit._brief(obj)["receipt_sha256"] == ref["sha256"])
    return dict(through=protocol["through"], study=report["version"], dates=tally["dates"], slots=tally["slots"],
                pending=slots["pending"], elapsed=slots["elapsed"], admitted=tally["usable_signals"],
                base=slots["base"]["quote_conditions_only"], stress=slots["stress"]["quote_conditions_only"])


def boundary(reader, obj, ref):
    from . import minute_boundary_followup_run as followup

    replay = obj["replay"]
    audit = followup.verify(reader.settings, ref["sha256"])
    parent = reader.json(replay["source"])
    stats = obj["summary"]
    _require(audit["enabled"] and audit["followup_count"] == 2 and audit["summary"] == stats
             and audit["reason"] is None and stats["securities"] == 21
             and stats["same_vendor_as_high_frequency"] and stats["shifts_applied"] is False
             and obj["status"] == "processed" and obj["research_ready"] is False
             and obj["replaces_minutes"] is False and audit["prefix_count"] == 15
             and stats["supports_ifind"] + stats["supports_panda"] + stats["uncertain"] == stats["episodes"])
    days = []
    for source in replay["chain"]:
        entry = reader.json(source)
        days.append(entry["request"]["day"])
        reader.file(entry["reply"])
    for row in obj["followups"]:
        raw = reader.json(row["receipt"])
        _require(reader.json(raw["attempt"])["request"] == row["request"])
        days.append(row["request"]["day"])
    _require(len(days) == stats["securities"] and parent["complete"] is True)
    return dict(parent=replay["source"], through=max(days), **stats)


def notices(reader, obj, ref):
    from . import notice_evidence as audit

    verified = audit.verify(reader.settings, ref["sha256"])
    rows, meter = verified["entries"], verified["metering"]
    cases = obj["scope"]["cases"]
    _require(obj["entries"] == rows and len(cases) == len(rows) == audit.CAP and not meter["unknown"]
             and meter["attempts"] == meter["bills_equal_row_counts"]
             and all(v["status"] == "observed" for v in rows))
    finance = status = 0
    for item, case in zip(rows, cases, strict=True):
        reader.file(item["raw"])
        _require(item["query"] == case["query"] and all(r["pit_verified"] is False for r in item["rows"]))
        if case["stage"] == "csmar":
            finance += any(r["reportTitle"] == case["title"] and r["reportDate"] == case["declared"]
                           for r in item["rows"])
        else:
            verb = "实施" if case["observed_st"] else "撤销"
            status += any("风险警示" in r["reportTitle"] and verb in r["reportTitle"]
                          and not any(bad in r["reportTitle"] for bad in ("申请撤销", "受托管理"))
                          for r in item["rows"])
    return dict(through=max(r["query"]["endrDate"] for r in rows), finance=finance, status=status, **meter)
