"""分钟续跑准入。保留生成时的源码指纹，已发布日不随运行器升级自动降级。"""

from __future__ import annotations

from .infra.database import memory_database
from .minute_quality import CONTRACT, QUALITY_SHA

# All four byte streams implement the same V1 checks. The two source revisions
# differ only by import locations; each has an LF and a CRLF representation.
# A future implementation is *not* assumed equivalent merely because it uses V1.
_EQUIVALENT_V1 = frozenset(
    {
        "c06e8f6a53c42cf84f214cc2187b9f627a656cc4e8089a059bbe185a28d173b2",
        "04df6ff569edc352cc54ca2dfc97df56544810f85127b3b3ba45dc2c2295a9e5",
        "de07eb676df20c36409dfa60af63ec0f42a2eeb0cca2d9f9f60ad283490cd81d",
        "3c453101fef56595744842e850e37fdaed147e18fb0479dad9604ce677c4d62d",
    }
)


def compatible_quality(record: dict, *, active: str = QUALITY_SHA) -> bool:
    inputs = record.get("inputs", {})
    original = inputs.get("quality_sha256")
    if inputs.get("contract") != CONTRACT or not original or not active:
        return False
    return original == active or (
        CONTRACT == "minute-ohlc-v1" and original in _EQUIVALENT_V1 and active in _EQUIVALENT_V1
    )


def valid_checkpoint(checkpoint: dict, record: dict) -> bool:
    """Never substitute a 'compatible' digest for the actual producer in a checkpoint."""
    return (
        compatible_quality(record) and checkpoint.get("quality_sha256") == record["inputs"]["quality_sha256"]
    )


def replacement_issue(reader, previous: dict, candidate: dict) -> str | None:
    """A background retry may close gaps, but must not revoke other accepted quotes."""
    if previous["trade_date"] != candidate["trade_date"]:
        return "minute_trade_date_changed"
    if previous["version"] == candidate["version"]:
        return None
    if previous["inputs"].get("opening_review"):
        return "minute_opening_review_requires_revalidation"
    for adjustment in ("plain", "post"):
        before = previous["statistics"][adjustment]
        after = candidate["statistics"][adjustment]
        if after["rows"] < before["rows"] or after["securities"] < before["securities"]:
            return "minute_accepted_coverage_regressed"
    before_path = reader.file(previous["files"]["coverage"])
    after_path = reader.file(candidate["files"]["coverage"])
    with memory_database() as db:
        lost = db.execute(
            """select count(*) from read_parquet(?) a
               where a.status='accepted' and not exists (
                 select 1 from read_parquet(?) b
                 where b.status='accepted' and a.trade_date=b.trade_date
                   and a.security_id=b.security_id and a.stock_code=b.stock_code
                   and a.adjustment=b.adjustment
                   and (a.shares_verified is not true or b.shares_verified is true)
                   and (a.cny_verified is not true or b.cny_verified is true)
               )""",
            [str(before_path), str(after_path)],
        ).fetchone()
        if not lost or lost[0]:
            return "minute_accepted_coverage_regressed"
    return None
