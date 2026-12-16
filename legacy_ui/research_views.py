"""Quality and prediction views over frozen evidence."""
from datetime import date, timedelta
from pathlib import Path
import re
from time import perf_counter

from quant_core.workbench_api import DuckDBError
import pandas as pd

from quant_core.top4_diagnostics import prepare_factors
from legacy_ui.data import LOG, Ref, SourceError


def monthly_quality(research):
    lifecycle = {}
    if research.audit:
        result = research.query("lifecycle_counts", """
            SELECT period, count(*) AS n FROM read_parquet(?) GROUP BY period
            """, [research.output("audit", "lifecycle_month_conflicts")])
        lifecycle = dict(zip(result.period, result.n))
    rows = []
    for period in research.months:
        month = research.history["monthly"][period]
        mart = research.mart(period)
        rows.append(dict(month["four_field_coverage"], period=period,
                         post_open=month["verified_post_open_rows"] / month["security_days"],
                         features=mart["features_valid"] / mart["rows"],
                         label=mart["labels"]["20"]["valid"] / mart["rows"],
                         identity=month["identity_warning_rows"],
                         lifecycle=lifecycle.get(period, 0) if research.audit else None))
    return pd.DataFrame(rows)


def stock_events(research, code):
    rows = []
    # This reviewed audit table classifies the sampled cases with the public evidence links.
    document = Path(__file__).resolve().parents[1] / "docs/history_security_identity_audit.md"
    for line in document.read_text(encoding="utf-8").splitlines():
        cells = line.strip("| ").split(" | ")
        if len(cells) != 4 or not code or code not in cells[0] or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cells[1]):
            continue
        urls = re.findall(r"\]\((https://[^)]+)\)", cells[3])
        rows.append(dict(security=cells[0], date=cells[1], event=cells[2],
                         source=urls[0] if urls else "", source_2=urls[1] if len(urls) > 1 else "",
                         known_at=None, version="history_security_identity_audit.md"))
    if research.audit:
        facts = research.query("lifecycle_facts", """
            SELECT * FROM read_parquet(?) WHERE stock_code=? ORDER BY date,kind
            """, [research.output("audit", "lifecycle_facts")], parameters=(code,))
        rows.extend(dict(security=code, date=str(x.date)[:10], event=x.kind,
                         source=x.source_url, known_at=None, version=x.evidence_id)
                    for x in facts.itertuples())
        for item in research.audit["legacy_resolutions"].values():
            if code not in ("300114.SZ", "302132.SZ"):
                break
            official = research.read(Ref.parse(item["official"]))
            if code in (official["old_code"], official["new_code"]):
                evidence = Ref.parse(official["document"])
                research.used.add(evidence)
                research.reader.verify(evidence)
                rows.append(dict(security=f"{official['old_code']} → {official['new_code']}",
                                 date=official["effective_date"], event="已确认同一证券连续变码",
                                 source=official["source_url"], known_at=official["issuer_notice_date"],
                                 version=item["official"]["sha256"]))
                break
    if research.attribution:
        facts_ref = Ref.parse(research.attribution["facts"])
        for fact in research.read(facts_ref)["facts"]:
            if fact["stock_code"] == code:
                official = fact["official"]
                evidence = Ref.parse(official["document"])
                research.used.add(evidence)
                research.reader.verify(evidence)
                rows.append(dict(security=code, date=fact["date"], event=fact["kind"],
                                 source=official["url"], known_at=None, version=facts_ref.sha256))
    return pd.DataFrame(rows).sort_values("date", ignore_index=True) if rows else pd.DataFrame()


TOPN = {"Top4": 4, "Top10": 10, "Top20": 20, "Top50": 50, "Q1": None}
TIER_RANKS = """
    ranks AS (
        SELECT stock_code,security_id,trade_date,xgb,xgb_rank,label_open_post_20,label_open_post_status_20,
          count(*) OVER (PARTITION BY trade_date) AS pool FROM rank_file
        WHERE stage='test' AND trade_date BETWEEN ? AND ?
    ), tier AS (SELECT * FROM ranks WHERE xgb_rank<=coalesce(?,ceil(pool/5.0)))
"""


def test_rank_start(research):
    # A decision can precede the first test-period entry.
    return date.fromisoformat(research.model["spec"]["test_start"][:10]).replace(day=1) - timedelta(days=1)


def topn_sample(research, tier, start, end):
    start = max(start, test_rank_start(research))
    months = research.periods(start, end)
    return research.query("topn_scatter", f"""
        WITH rank_file AS (SELECT * FROM read_parquet(?)),
        price_file AS (SELECT stock_code,trade_date,amount_cny FROM read_parquet(?, union_by_name=true, hive_partitioning=false)),
        {TIER_RANKS}, sampled AS (
          SELECT * FROM tier
          ORDER BY hash(stock_code,trade_date), trade_date,stock_code LIMIT 1200
        )
        SELECT r.*, p.amount_cny FROM sampled r LEFT JOIN
          price_file p USING(stock_code,trade_date)
        ORDER BY r.trade_date,r.stock_code
        """, research.ranks(start, end),
        [research.core_file(p, "daily_prices") for p in months],
        parameters=(start, end, TOPN[tier]))


def topn_repeats(research, tier, start, end, code, page, page_size):
    start = max(start, test_rank_start(research))
    return research.query("topn_repeats", f"""
        WITH rank_file AS (SELECT * FROM read_parquet(?)), {TIER_RANKS}
        SELECT stock_code,count(*) AS selections FROM tier WHERE (?='' OR stock_code=?)
        GROUP BY stock_code ORDER BY selections DESC,stock_code LIMIT ? OFFSET ?
        """, research.ranks(start, end),
        parameters=(start, end, TOPN[tier], code, code, page_size + 1, page * page_size))


def sample_volatility(research, sample, period):
    """Reuse frozen diagnostic windows for one month and the required prior market days."""
    started = perf_counter()
    end_index = research.months.index(period)
    months = research.months[max(0, end_index - 2):end_index + 1]
    calendar = pd.to_datetime([
        row["trade_date"][:10] for month in months
        for row in research.history["monthly"][month]["daily_coverage"]
    ])
    refs = {name: [research.core_file(month, name) for month in months]
            for name in ("daily_prices", "adjusted_close", "status_daily")}
    refs["mart"] = [Ref.parse(research.mart(month)["partition"]) for month in months]
    sources = {name: [str(research.reader.verify(ref)) for ref in group] for name, group in refs.items()}
    research.used.update(ref for group in refs.values() for ref in group)
    try:
        with research.reader.connection() as con:
            prepare_factors(con, sources, calendar, identities=sample.security_id.unique().tolist())
            con.register("scatter_sample", sample[["stock_code", "trade_date"]])
            result = con.execute("""SELECT s.stock_code,s.trade_date,f.realized_vol
                FROM scatter_sample s LEFT JOIN factors f USING(stock_code,trade_date)""").df()
    except DuckDBError as error:
        raise SourceError("样本波动率查询失败，请缩小日期范围") from error
    LOG.info("sample_volatility elapsed_ms=%.1f rows=%d parquet=%d",
             (perf_counter() - started) * 1000, len(result), sum(map(len, refs.values())))
    return sample.merge(result, on=["stock_code", "trade_date"], validate="one_to_one")
