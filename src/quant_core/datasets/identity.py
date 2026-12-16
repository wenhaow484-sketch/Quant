"""Conservative listing age on a frozen market calendar."""

import pandas as pd
from ..infra.database import memory_database


def listing_evidence(reader, market, end):
    """A dated valid quote proves an identity was listed by that session, even across halts."""
    history = [item for m, item in sorted(market["months"].items()) if m <= end]
    dates = pd.Index(sorted({d for item in history for d in item["calendar"]}))
    paths = [str(reader.file(item["data"])) for item in history]
    with memory_database() as db:
        first = (
            db.execute(
                """
            SELECT security_id, min(trade_date)::VARCHAR AS first_day
            FROM read_parquet(?, hive_partitioning=false)
            WHERE NOT identity_warning AND units_verified AND (open > 0 OR close > 0)
            GROUP BY security_id
        """,
                [paths],
            )
            .df()
            .set_index("security_id")["first_day"]
            .str[:10]
        )
    return dates, first


def listed_sessions(frame, calendar, first_day):
    observed = frame["security_id"].map(first_day)
    start = calendar.get_indexer(observed)
    today = calendar.get_indexer(frame["trade_date"])
    age = pd.Series(today - start + 1, index=frame.index, dtype="Int32")
    return age.where((start >= 0) & (today >= start))
