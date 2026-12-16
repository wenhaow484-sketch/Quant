"""Read models for selected market releases and their pinned factor partitions."""

from collections import Counter
from functools import lru_cache
import json
import re

from quant_core.workbench_api import readonly_connection
import pandas as pd

from quant_core.config import within_root
from quant_core.early_history_live import live_path
from quant_core.market_factor_sources import certified_seam
from quant_core.infra.publication import PublicationReader
from quant_core.workbench_factors import active_factors, REASONS


MARKET_FACTORS = {f.key: f for f in active_factors() if f.source != "finance"}
REASON_LABELS = {
    **REASONS,
    "valid": "有效",
    "outside_candidate_pool": "当日未入池",
    "insufficient_consecutive_history": "连续历史交易日不足",
    "historical_identity_conflict": "窗口内证券身份待核",
    "unverified_adjustment_boundary": "跨月复权接缝未经核验",
    "historical_suspension": "窗口内出现停牌",
    "unknown_window_status": "窗口内交易状态未知",
    "missing_or_invalid_price": "窗口内价格缺失或无效",
    "invalid_field": "行情字段无效",
    "units_unverified": "单位待核验",
    "suspension_or_unknown_status": "停牌或交易状态未知",
    "identity_unverified": "证券身份待核验",
    "insufficient_contiguous_history": "连续历史交易日不足",
    "invalid_window_input": "窗口内输入有缺失",
    "unverified_post_bridge": "跨月复权接缝未经核验",
    "division_by_zero": "公式分母为零",
    "invalid_log_domain": "对数输入不为正",
    "nonfinite_result": "计算结果非有限数",
}
CORE_WAIT = "Core 已验收，因子待发布"
CORE_MISSING = "Core 待验收"
FORMULA_WAIT = "公式分区待发布"


def release_refs(settings, current):
    """The release directory contains immutable manifests named by their own digest."""
    refs = {current["sha256"]: current}
    folder = within_root(settings.warehouse, "reports/market_factor_history_v1/releases")
    for path in sorted(folder.glob("*.json"), reverse=True):
        if re.fullmatch(r"[0-9a-f]{64}", path.stem):
            refs.setdefault(
                path.stem, dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=path.stem)
            )
    return refs


def verified_cell(stats, eligible, valid_key="valid", reasons_key="reasons"):
    valid = stats[valid_key]
    reasons = dict(stats[reasons_key])
    recorded_valid = reasons.pop("valid", valid)
    if (
        type(valid) is not int
        or not 0 <= valid <= eligible
        or recorded_valid != valid
        or any(type(n) is not int or n < 0 for n in reasons.values())
        or sum(reasons.values()) + valid != eligible
    ):
        raise ValueError("因子有效数与缺失原因未对回合格证券日")
    return dict(ok=valid, why=reasons)


@lru_cache(maxsize=1024)
def _formula_month(path, sha256):
    """Caller rechecks the immutable file against this digest before every lookup."""
    return json.loads(path.read_bytes())


class MarketFactorView:
    def __init__(self, settings, reference, manifest, formulas):
        if manifest.get("kind") != "market_factor_history_v1" or manifest.get("research_ready") is not False:
            raise ValueError("行情因子发布类型或用途不符")
        self.reference, self.manifest = reference, manifest
        self.reader = PublicationReader(settings)
        self.parts = manifest["months"]
        self.months = sorted(manifest["periods"])
        self.cores = set(manifest["core_months"])
        if (
            not self.months
            or len(set(self.months)) != len(self.months)
            or not set(self.parts) <= self.cores <= set(self.months)
        ):
            raise ValueError("行情月份清单与 Core 验收范围不符")
        self.formulas = formulas
        self.names = {k: f.name for k, f in MARKET_FACTORS.items()}
        self.names.update(
            {
                key: record["name"] + " · " + record["definition"]["sha256"][:8]
                for key, record in formulas.items()
            }
        )
        self._formula_parts = {}

    def update_pending_cores(self):
        """Only annotate missing partitions with separately accepted, plan-bound Core evidence."""
        sources = self.manifest.get("sources", {})
        if not sources.get("early_plan"):
            return None
        plan = self.reader.json(sources["early_plan"])
        path = live_path(self.reader.settings, plan)
        if not path.is_file():
            return None
        live = self.reader.json(json.loads(path.read_bytes()))
        if live["kind"] != "early_history_live_v1" or live["plan"] != sources["early_plan"]:
            raise ValueError("Core 进度登记与所选行情的早期计划不一致")
        checkpoint = live["refs"]["progress"]
        progress = self.reader.json(checkpoint)
        if progress["plan_fingerprint"] != plan["fingerprint"]:
            raise ValueError("Core 进度清单绑定的计划不符")
        self.cores.update(set(progress["months"]).intersection(self.months))
        return checkpoint

    def seam(self, month):
        """只使用所选行情版绑定的接缝清单和实际参与计算的月度证明。"""
        from quant_core.early_warmup import PERIOD as WARMUP_PERIOD

        sources = self.manifest.get("sources", {})
        left = str(pd.Period(month, freq="M") - 1)
        if left == WARMUP_PERIOD:
            reference = sources.get("warmup_seam")
            if reference and self.reader.json(reference).get("warmup") != sources.get("warmup"):
                raise ValueError("前序行情接缝与所选版本不匹配")
        else:
            index = sources.get("market_seams")
            if not index:
                return None
            registry = self.reader.json(index)
            if registry["kind"] != "market_seams_v1" or registry["plan"] != sources["early_plan"]:
                raise ValueError("行情接缝清单与所选版本不匹配")
            reference = registry["seams"].get(left + ":" + month)
        if not reference:
            return None
        parts = self.parts | self.manifest.get("context_months", {})
        pair = {p: parts[p]["source"] for p in (left, month)}
        result = certified_seam(self.reader, reference, sources["early_plan"], left, month, pair)
        if not all(ref in self.parts[month]["proofs"] for ref in result["open_proofs"]):
            raise ValueError("月分区没有绑定全部已登记的开收盘证明")
        return dict(left=left, reference=reference, **result)

    def formula_part(self, key, month):
        ident = (key, month)
        if ident not in self._formula_parts:
            record = self.formulas[key]
            reference = record["months"][month]
            document = _formula_month(self.reader.file(reference), reference["sha256"])
            if document["period"] != month or document["definition"] != record["definition"]:
                raise ValueError("公式月份与登记定义不符")
            self._formula_parts[ident] = document
        return self._formula_parts[ident]

    def pending(self, key, month):
        if month not in self.parts:
            return CORE_WAIT if month in self.cores else CORE_MISSING
        if key in self.formulas and month not in self.formulas[key]["months"]:
            return FORMULA_WAIT
        return ""

    def cell(self, key, month):
        pending = self.pending(key, month)
        if pending:
            return {"pending": pending}
        part = self.parts[month]
        if key in MARKET_FACTORS:
            return verified_cell(part["summary"][key], part["eligible"])
        stats = self.formula_part(key, month)["statistics"]
        if stats["candidates"] != part["eligible"]:
            raise ValueError("公式与行情发布的当日候选数不一致")
        return verified_cell(stats, part["eligible"], reasons_key="missing_reasons")

    def timeline(self, months, selected):
        rows = [
            dict(
                key=key,
                name=name,
                group="内置行情" if key in MARKET_FACTORS else "登记公式",
                cells=[self.cell(key, month) for month in months],
            )
            for key, name in self.names.items()
        ]
        return dict(
            months=months,
            totals=[self.parts[m]["eligible"] if m in self.parts else None for m in months],
            rows=rows,
            reasons=REASON_LABELS,
            issues={},
            selected=selected,
            market=True,
        )

    def days(self, key, month):
        part = self.parts[month]
        if key in MARKET_FACTORS:
            quality = self.reader.json(part["quality"])
            if quality["period"] != month:
                raise ValueError("行情质量分区不符")
            rows = [row for row in quality["daily"] if row["factor"] == key]
        else:
            rows = self.formula_part(key, month)["statistics"]["daily"]
        days = [
            dict(date=row["trade_date"], eligible=row["eligible"], **verified_cell(row, row["eligible"]))
            for row in rows
        ]
        summary = self.cell(key, month)
        why: Counter[str] = Counter()
        for row in days:
            why.update(row["why"])
        if (
            [r["date"] for r in days] != part["calendar"]
            or sum(r["eligible"] for r in days) != part["eligible"]
            or sum(r["ok"] for r in days) != summary["ok"]
            or dict(why) != summary["why"]
        ):
            raise ValueError("逐日覆盖与版本月度汇总不符")
        return days

    def securities(self, key, month, day, query="", missing_only=False, limit=100):
        if (
            key not in self.names
            or self.pending(key, month)
            or day not in self.parts[month]["calendar"]
            or type(limit) is not int
            or not 1 <= limit <= 200
            or len(query) > 64
        ):
            raise ValueError("证券日查询范围无效")
        base = self.reader.file(self.parts[month]["data"])
        params = [str(base)]
        source = "read_parquet(?) b"
        if key in MARKET_FACTORS:
            # Identifiers come exclusively from the fixed registry.
            value, status = f'b."{key}"', f'b."{key}_status"'
        else:
            extra = self.reader.file(self.formula_part(key, month)["data"])
            source += " LEFT JOIN read_parquet(?) f USING (trade_date, security_id)"
            params.append(str(extra))
            value, status = "f.value", "f.status"
        conditions = []
        params.append(day)
        if missing_only:
            conditions.append("entry_candidate AND factor_value IS NULL")
        if query:
            conditions.append("(starts_with(stock_code, ?) OR starts_with(security_id, ?))")
            params.extend([query, query])
        # Rank the entire eligible daily cross-section before applying the user's search or row limit.
        sql = (
            f"""
            WITH day_rows AS (
                SELECT b.*, {value} AS factor_value, {status} AS factor_status,
                    b.entry_candidate AND isfinite({value}) IS TRUE AS scored
                FROM {source} WHERE b.trade_date = ?
            ), ranked AS (
                SELECT *, count(*) FILTER (WHERE scored) OVER () AS rank_denominator,
                    CASE WHEN scored THEN rank() OVER (PARTITION BY scored ORDER BY factor_value)
                      + (count(*) OVER (PARTITION BY scored, factor_value) - 1) / 2.0 END AS mean_rank
                FROM day_rows
            )
            SELECT * EXCLUDE(scored), mean_rank/nullif(rank_denominator, 0) AS rank_percentile FROM ranked
            """
            + (" WHERE " + " AND ".join(conditions) if conditions else "")
            + " ORDER BY stock_code, security_id LIMIT ?"
        )
        with readonly_connection() as con:
            return con.execute(sql, [*params, limit]).df()
