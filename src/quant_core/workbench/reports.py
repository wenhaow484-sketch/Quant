"""冻结报告的只读投影。按需核验发布清单、注册和输出。"""

from dataclasses import asdict
from contextlib import closing
import json
import sqlite3

from quant_core.workbench_api import DuckDBError, query_parquet
import numpy as np
import pandas as pd

from quant_core.config import PROJECT_ROOT, within_root
from quant_core.experiment_plan import ExperimentPlan
from quant_core.infra.hashing import sha256
from quant_core.infra.publication import PublicationReader
from quant_core.published_experiments import research_sources
from quant_core.research_workflow import WorkflowStore
from quant_core.workbench_factors import RECOVERY_VERSION, active_factors, factors_for_version, REASONS

REASONS = {
    **REASONS,
    "version_scope_unresolved_v9": "财报版本、期间或合并范围仍有歧义",
    "financial_template_income": "金融专表营业收入尚不能与普通营业收入按同一口径比较",
    "no_published_report_within_window": "对照定期报告、发行文件和供应商历史版本，当时尚无已公开且在 250 天内的主报告",
    "old_input_version_unresolved": "旧底稿使用了后来披露的金额，当时可用的完整分子或分母仍缺证据",
    "negative_liabilities": "合并负债总额为负，仍需核对该金额的列报口径",
    "no_current_equity_anchor_with_matching_historical_package": "尚未找到与当期期末归母权益相符的历史报表版本",
    "printed_section_or_dated_version_unresolved": "权益明细或其当时可用的版本尚未核清",
    "explicit_nonordinary_edition_outside_signal_window": "已查到其他权益工具金额，但其披露版本不适用于这个交易日",
    "financial_template_ordinary_equity_not_verified": "金融报表中归属于普通股的权益金额尚未核实",
    "identity_bridge_not_available": "历史证券代码与报表主体尚未对应",
    "competing_ordinary_equity_versions": "同一日存在相互冲突的普通股权益版本",
    "parent_version_or_component_scope_mismatch": "归母权益的版本或组成范围尚未对齐",
}
REASONS.update(
    {"external_" + key: value + "，定位到的公告原件均未能取得" for key, value in list(REASONS.items())}
)


def local_json(name):
    return json.loads((PROJECT_ROOT / name).read_text(encoding="utf-8"))


def current_finance_version():
    """Only the verified data and matching quality references together publish a new UI version."""
    if (PROJECT_ROOT / "config/target_recovery_release_v1.json").is_file():
        if local_json("config/target_recovery_release_v1.json").get("published") is True:
            return RECOVERY_VERSION
    release_file = PROJECT_ROOT / "config/ml_complete_release_v9.json"
    if release_file.is_file():
        release = local_json("config/ml_complete_release_v9.json")
        if release.get("published"):
            return "v9"
    return "v8"


def source_issue(exc):
    if isinstance(exc, FileNotFoundError):
        return "本机缺少已登记的来源文件"
    if isinstance(exc, (KeyError, TypeError)):
        return "来源字段或版本不匹配"
    if isinstance(exc, ValueError) and "哈希" in str(exc):
        return "文件哈希与冻结清单不匹配"
    return "来源或账目未通过一致性核验"


SOURCE_ERRORS = (OSError, ValueError, KeyError, TypeError, DuckDBError, sqlite3.Error)


_QUALITY_INDEX_CACHE: dict[tuple, object] = {}


def _stat_sig(path):
    try:
        st = path.stat()
        return int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        return None


def cached_quality_index(settings, *, version="v7"):
    """按仓库路径与发布清单文件指纹缓存只读 QualityIndex（避免每次切页重读 70 份月度 JSON）。"""
    watched = (
        PROJECT_ROOT / "config/target_recovery_release_v1.json",
        PROJECT_ROOT / "config/workbench_target_recovery_v1.json",
        PROJECT_ROOT / "config/ml_complete_release_v9.json",
        PROJECT_ROOT / "config/ml_disclosure_release_v8.json",
        PROJECT_ROOT / "config/ml_coverage_release_v7.json",
        PROJECT_ROOT / "config/workbench_quality_v1.json",
    )
    key = (str(settings.warehouse.resolve()), version, *(_stat_sig(p) for p in watched))
    hit = _QUALITY_INDEX_CACHE.get(key)
    if hit is not None:
        return hit
    built = QualityIndex(settings, version=version)
    if len(_QUALITY_INDEX_CACHE) >= 12:
        _QUALITY_INDEX_CACHE.clear()
    _QUALITY_INDEX_CACHE[key] = built
    return built


def release_factors(version, factors=None):
    items = active_factors() if factors is None else factors
    return factors_for_version(version, items) if version in ("v8", "v9", RECOVERY_VERSION) else tuple(items)


class QualityIndex:
    def __init__(self, settings, factors=None, *, version="v7"):
        if version not in ("v7", "v8", "v9", RECOVERY_VERSION):
            raise ValueError("未知财务质量版本")
        self.reader = PublicationReader(settings)
        self.items = release_factors(version, factors)
        self.months = list(pd.period_range("2021-01", "2026-10", freq="M").astype(str))
        self.parts, self.issues, self.compatible = {}, {}, set()
        self.digest = ""
        self.changes = {}
        self.endpoint_gaps = None
        self.residual_ref = None
        self.book_ref = None
        try:
            if version == RECOVERY_VERSION:
                release = local_json("config/target_recovery_release_v1.json")
                ref = local_json("config/workbench_target_recovery_v1.json")
                if release.get("published") is not True or release["version"] != version:
                    raise ValueError("待发布的财务来源")
            elif version in ("v8", "v9"):
                release = local_json(
                    "config/ml_complete_release_v9.json"
                    if version == "v9"
                    else "config/ml_disclosure_release_v8.json"
                )
                ref = release["quality"]
            else:
                release = local_json("config/ml_coverage_release_v7.json")
                ref = local_json("config/workbench_quality_v1.json")
            root = self.reader.json(ref)
            if (
                root["kind"] != "workbench_factor_quality_v1"
                or sorted(root["months"]) != self.months
                or root["dependencies"]["finance"] != release["panel"]
                or root["dependencies"]["market"] != research_sources()["price_volume_v1"]["comparison"]
            ):
                raise ValueError("冻结版本不一致")
            if version == RECOVERY_VERSION:
                panel = self.reader.json(release["panel"])
                audit = self.reader.json(release["quality"])
                if (
                    root["dependencies"]["audit"] != release["quality"]
                    or audit["dependencies"]["panel"] != release["panel"]
                    or root["coverage"] != panel["outputs"]["summary"]
                    or root["audit_summary"] != audit["outputs"]["audit"]
                ):
                    raise ValueError("补缺结果与工作台索引版本不一致")
                summary = self.reader.json(root["coverage"])
                if summary["version"] != version:
                    raise ValueError("覆盖汇总版本不一致")
                self.changes = {r["factor"]: r for r in summary["coverage"] if r["pool"] == "price_volume"}
                self.endpoint_gaps = self.reader.json(root["audit_summary"])["only_roe_roa_endpoints"]
                self.residual_ref = audit["outputs"].get("residual")
                self.book_ref = panel["dependencies"].get("sources", {}).get("book")
            self.digest = ref["sha256"]
            self.compatible = {f.key for f in self.items if root["series"].get(f.key) == asdict(f)}
            for month, part_ref in root["months"].items():
                try:
                    self.parts[month] = self.reader.json(part_ref)
                except SOURCE_ERRORS as exc:
                    self.issues[month] = source_issue(exc)
        except SOURCE_ERRORS as exc:
            self.issues = dict.fromkeys(self.months, source_issue(exc))

    def cell(self, month, key):
        if month in self.issues or key not in self.compatible:
            return None
        return self.parts[month]["statistics"]["factors"].get(key)

    def overview(self):
        if self.issues:
            return None, None
        all_stats = [p["statistics"] for p in self.parts.values()]
        return sum(m["total"] for m in all_stats), sum(m["joint"] for m in all_stats)

    def rows(self, months=None):
        months = self.months if months is None else months
        total = (
            sum(self.parts[m]["statistics"]["total"] for m in months)
            if all(m in self.parts and m not in self.issues for m in months)
            else None
        )
        result = []
        for f in self.items:
            cells = [self.cell(month, f.key) for month in months]
            valid = sum(c["ok"] for c in cells) if all(c is not None for c in cells) else None
            result.append(dict(key=f.key, name=f.name, group=f.group, cells=cells, valid=valid, total=total))
        return result

    def timeline(self, months=None):
        months = self.months if months is None else months
        return dict(
            months=months,
            totals=[self.parts[m]["statistics"]["total"] if m in self.parts else None for m in months],
            rows=self.rows(months),
            reasons=REASONS,
            issues=self.issues,
        )

    def days(self, month, key):
        if month not in self.months or self.cell(month, key) is None:
            raise ValueError("所选因子月份待核")
        part = self.parts[month]
        day = self.reader.json(part["outputs"]["daily"])
        values = day["factors"][key]
        if (
            len(values) != len(day["totals"])
            or len(values) != len(day["dates"])
            or sum(day["totals"]) != part["statistics"]["total"]
            or sum(v["ok"] for v in values) != self.cell(month, key)["ok"]
        ):
            raise ValueError("逐日统计与月度不一致")
        return [dict(day=d, total=n, **v) for d, n, v in zip(day["dates"], day["totals"], values)]

    def missing_securities(self, key, daily):
        """Reconcile the pinned security ledger with the selected day's published reason counts."""
        if not self.residual_ref or key not in self.compatible:
            raise ValueError("本版缺少证券级缺失索引")
        day = daily["day"]
        join, reason, params = "", "g.reason", []
        if key == "bp":
            if not self.book_ref:
                raise ValueError("本版缺少 BP 缺失原因底稿")
            book = self.reader.json(self.book_ref)
            params.append(str(self.reader.file(book["outputs"]["remaining"])))
            join = """LEFT JOIN read_parquet(?) b
                ON g.reason='ordinary_equity_scope_or_version' AND
                (g.month_key,g.ord,g.security_id,g.trade_date)=(b.month_key,b.ord,b.security_id,b.trade_date) """
            reason = "coalesce(b.remaining_reason,g.reason)"
        table = parquet(
            self.reader.file(self.residual_ref),
            select=f"g.stock_code,g.security_id,g.report_period::VARCHAR AS report_period,{reason} AS reason",
            where="g "
            + join
            + "WHERE g.price_volume_valid AND g.month_key=? AND g.trade_date::DATE=?::DATE AND g.factor=?",
            params=[*params, day[:7], day, key],
            order="ORDER BY g.stock_code,g.security_id",
        )
        if (
            table.security_id.isna().any()
            or table.security_id.duplicated().any()
            or len(table) != daily["total"] - daily["ok"]
            or table.reason.value_counts().to_dict() != {k: n for k, n in daily["why"].items() if n}
        ):
            raise ValueError("证券级缺失数量或原因与所选交易日汇总不符")
        return table


def parquet(path, select="*", where="", params=(), order=""):
    # Identifiers and clauses are constants from this module. All user selections are bound values.
    return query_parquet(path, select=select, where=where, params=params, order=order)


class Archive:
    def __init__(self, settings, source_id):
        self.reader = PublicationReader(settings)
        self.ref = research_sources()[source_id]["comparison"]
        self.report = self.reader.json(self.ref)
        self.plan = ExperimentPlan.from_record(self.report["configuration"])
        static = source_id == "price_volume_v1"
        kind = "price_volume" if static else "scheduled"
        sample_check = "same_sample_keys" if static else "same_candidate_pool"
        if (
            self.report["kind"] != kind + "_comparison_v1"
            or self.report["validation"].get(sample_check) is not True
            or self.report.get("schema_version") != (1 if static else 2)
            or self.report.get("research_ready") is not False
            or self.report["status"] != "complete"
            or self.report["plan_hash"] != self.plan.plan_hash
        ):
            raise ValueError("比较发布与登记不符")
        reg = self.reader.json(self.report["registration"])
        self.registered_at = reg.get("registered_at")
        if reg["plan_hash"] != self.plan.plan_hash or self.reader.json(reg["plan"]) != self.plan.record():
            raise ValueError("注册方案冲突")
        refs = self.report["experiments"] if static else [self.report["experiment"]]
        self.cells: dict[str, tuple[dict, str, str]] = {}
        for ref in refs:
            run = self.reader.json(ref)
            if (
                run["kind"] != kind + "_experiment_v1"
                or run["status"] != "complete"
                or run["plan_hash"] != self.plan.plan_hash
                or run["registration"] != self.report["registration"]
                or run["backtest_contract"] != self.plan.backtest.record()
            ):
                raise ValueError("账户与研究契约不匹配")
            for name in [run["model_name"]] if static else run["cells"]:
                if name in self.cells:
                    raise ValueError("登记中存在重复模型")
                self.cells[name] = (run, "" if static else name + "/", ref["sha256"])
        expected = (
            {m.name for m in self.plan.models}
            if static
            else {
                m.name + "_" + schedule
                for m in self.plan.models
                for schedule in self.plan.training_schedule["policies"]
            }
        )
        if set(self.cells) != expected:
            raise ValueError("模型组合与登记不一致")

    def output(self, name, cell=None):
        run, prefix, _ = (self.report, "", "") if cell is None else self.cells[cell]
        return self.reader.file(run["outputs"][prefix + name + ".parquet"])

    def phases(self, cell):
        rows = parquet(
            self.output("phase_metrics", cell), where="WHERE model=?", params=[cell], order="ORDER BY phase"
        )
        if rows.phase.tolist() != sorted(self.plan.phases):
            raise ValueError("相位账本不完整")
        return rows

    def model_results(self, stage):
        path = self.output("daily_metrics")
        # The static comparison also publishes a reversal rule outside the XGBoost family.
        slots = ",".join("?" for _ in self.cells)
        frame = parquet(
            path,
            where="WHERE stage=? AND model IN (" + slots + ")",
            params=[stage, *self.cells],
            order="ORDER BY trade_date, model",
        )
        if frame.empty:
            return pd.DataFrame()
        if (
            frame.duplicated(["model", "trade_date"]).any()
            or set(frame.model) != set(self.cells)
            or not frame.groupby("trade_date").model.nunique().eq(len(self.cells)).all()
            or frame.groupby("trade_date")[["candidates", "labels_observed"]].nunique().gt(1).any().any()
        ):
            raise ValueError("同阶段的候选或日期不匹配")
        result = []
        for name, group in frame.groupby("model", sort=False):
            feature = next(m for m in self.plan.models if m.name == name.split("_")[0])
            result.append(
                dict(
                    model=name,
                    features=" / ".join(feature.feature_names),
                    days=len(group),
                    valid=int(group.rank_ic.count()),
                    pairs=int(group.labels_observed.sum()),
                    start=str(group.trade_date.min().date()),
                    end=str(group.trade_date.max().date()),
                    ic=group.ic.mean(),
                    rank_ic=group.rank_ic.mean(),
                    **{"q" + str(i): group[f"q{i}_return"].mean() for i in range(1, 6)},
                )
            )
        return pd.DataFrame(result)


BENCHMARKS = {"沪深300": "000300.SH", "中证500": "000905.SH", "中证1000": "000852.SH", "关闭": None}


def benchmark(reader, dates, code):
    if code not in BENCHMARKS.values() or code is None:
        raise ValueError("未知基准")
    ref = local_json("docs/research_reference_summary.json")["dataset"]
    outputs = reader.json(ref)["outputs"]
    pieces = [
        parquet(
            reader.file(outputs["indices_" + month]),
            "trade_date, open, close, return_type",
            "WHERE index_code=?",
            [code],
        )
        for month in sorted({d[:7] for d in dates})
    ]
    index = pd.concat(pieces).sort_values("trade_date")
    index.index = index.trade_date.dt.strftime("%Y-%m-%d")
    aligned = index.loc[dates[0] : dates[-1]]
    if (
        aligned.index.tolist() != dates
        or not aligned.return_type.eq("price_index_no_dividend_reinvestment").all()
        or not np.isfinite(aligned.open.iloc[0])
        or aligned.open.iloc[0] <= 0
        or not np.isfinite(aligned.close).all()
        or not aligned.close.gt(0).all()
    ):
        raise ValueError("指数与账户日期未对齐")
    return (aligned.close / aligned.open.iloc[0]).tolist()


def account(archive, cell, phase):
    if phase not in archive.plan.phases:
        raise ValueError("相位未登记")
    condition = "WHERE strategy=? AND phase=? AND scenario=?"
    params = [cell, phase, "base"]
    nav = parquet(
        archive.output("nav", cell),
        "date,cash,equity,locked_value,positions,gross_traded,costs",
        where=condition,
        params=params,
        order="ORDER BY date",
    )
    if (
        nav.empty
        or not nav.date.is_unique
        or not np.isfinite(nav.drop(columns="date")).all().all()
        or not nav.equity.gt(0).all()
    ):
        raise ValueError("账户净值不完整")
    initial = archive.plan.backtest.initial_cash
    dates = nav.date.dt.strftime("%Y-%m-%d").tolist()
    rows = [
        dict(
            date=d,
            cash=float(t.cash),
            equity=float(t.equity),
            nav=float(t.equity / initial),
            locked=float(t.locked_value),
            holdings=[],
            orders=[],
        )
        for d, t in zip(dates, nav.itertuples())
    ]
    by_date = {r["date"]: r for r in rows}
    issues = {}
    try:
        ledger = parquet(
            archive.output("holdings", cell),
            "date,stock_code,value,mark_date,stale,overdue",
            where=condition,
            params=params,
            order="ORDER BY date, security_id, entry_date",
        )
        for h in ledger.itertuples():
            rec = by_date[str(h.date.date())]
            if (
                pd.isna(h.mark_date)
                or h.mark_date > h.date
                or not np.isfinite(h.value)
                or h.value < 0
                or pd.isna(h.stale)
                or pd.isna(h.overdue)
            ):
                raise ValueError("估值日期或持仓金额不符")
            rec["holdings"].append(
                dict(
                    code=h.stock_code,
                    value=h.value,
                    weight=h.value / rec["equity"],
                    stale=bool(h.stale),
                    overdue=bool(h.overdue),
                    mark=str(h.mark_date.date()),
                )
            )
        for t, rec in zip(nav.itertuples(), rows):
            if (
                len(rec["holdings"]) != t.positions
                or abs(sum(h["value"] for h in rec["holdings"]) + rec["cash"] - rec["equity"]) > 0.01
            ):
                raise ValueError("持仓账本与净值不符")
            locked = sum(h["value"] for h in rec["holdings"] if h["stale"] or h["overdue"])
            if abs(locked - rec["locked"]) > 0.01:
                raise ValueError("锁仓与账户不符")
    except SOURCE_ERRORS as exc:
        issues["holdings"] = source_issue(exc)
        for rec in rows:
            rec["holdings"] = None
    try:
        orders = parquet(
            archive.output("orders", cell),
            "date,stock_code,side,units,gross,fee,slippage",
            where=condition + " AND status='simulated'",
            params=params,
            order="ORDER BY date, security_id, side",
        )
        if not np.isfinite(orders[["units", "gross", "fee", "slippage"]]).all().all():
            raise ValueError("成交账本金额缺失")
        for o in orders.itertuples():
            by_date[str(o.date.date())]["orders"].append(
                dict(
                    code=o.stock_code,
                    side=o.side,
                    units=float(o.units),
                    gross=float(o.gross),
                    fee=float(o.fee),
                    slippage=float(o.slippage),
                )
            )
        for t, rec in zip(nav.itertuples(), rows):
            gross = sum(o["gross"] for o in rec["orders"])
            cost = sum(o["fee"] + o["slippage"] for o in rec["orders"])
            if abs(gross - t.gross_traded) > 0.01 or abs(cost - t.costs) > 0.01:
                raise ValueError("成交金额或费用与当天账户不符")
    except SOURCE_ERRORS as exc:
        issues["orders"] = source_issue(exc)
        for rec in rows:
            rec["orders"] = None
    phases = archive.phases(cell)
    stats = phases.loc[phases.phase.eq(phase)].iloc[0].to_dict()
    if abs(rows[-1]["nav"] - 1 - stats["total_return"]) > 1e-8:
        raise ValueError("期末净值与相位发布不符")
    returns = pd.Series([initial, *nav.equity]).pct_change().dropna()
    stats.update(
        volatility=float(returns.std(ddof=1) * np.sqrt(252)), locked_days=int(nav.locked_value.gt(0).sum())
    )
    return rows, stats, phases, issues


def price_diagnostics(settings, factor):
    """Only inspect registered completed outputs. Never opens or initializes a writable jobs database."""
    store = WorkflowStore(PROJECT_ROOT, settings.data_root)
    db = store.path
    if not db.is_file():
        return []
    if db.resolve() != db or db.stat().st_nlink != 1:
        raise ValueError("诊断档案位置不符")
    reader = PublicationReader(settings)
    sources = research_sources()
    found, seen = [], set()
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
        jobs = con.execute(
            """SELECT job_id,request,result FROM diagnostic_jobs WHERE state='complete'
               AND json_extract(request,'$.method')='single-factor-average-rank-v1'
               AND EXISTS (SELECT 1 FROM json_each(request,'$.factor_ids') WHERE value=?)
               ORDER BY updated_at DESC, job_id""",
            (factor.key,),
        ).fetchall()
    for job_id, request, result in jobs:
        request = json.loads(request)
        if (
            request.get("method") != "single-factor-average-rank-v1"
            or factor.key not in request["factor_ids"]
            or request["source"] != sources[request["source_id"]]["comparison"]
        ):
            continue
        reader.json(request["source"])
        dest = store.diagnostic_dir(job_id)
        result = json.loads(result)
        if result["path"] != "report.json":
            raise ValueError("诊断发布路径冲突")
        ref = {"path": "report.json", "sha256": result["sha256"]}
        if sha256(within_root(dest, ref["path"])) != ref["sha256"]:
            raise ValueError("诊断报告哈希冲突")
        report = json.loads((dest / ref["path"]).read_text(encoding="utf-8"))
        original = {k: v for k, v in request.items() if k not in ("research_id", "research_version")}
        if (
            report["kind"] != "single_factor_diagnostic_v1"
            or report["status"] != "complete"
            or report["request"] != original
            or report["source"] != request["source"]
        ):
            raise ValueError("诊断与登记不匹配")
        if not any(
            f["factor_id"] == factor.key and f["version"] == factor.version for f in report["factors"]
        ):
            continue
        identity = (
            request["source"]["sha256"],
            request["stage"],
            request["start"],
            request["end"],
            factor.version,
            request["method"],
            request["min_samples"],
            request["groups"],
            tuple(report["outputs"][name]["sha256"] for name in ("daily", "yearly", "strata")),
        )
        if identity in seen:
            continue
        seen.add(identity)

        def data(name):
            r = report["outputs"][name]
            path = within_root(dest, r["path"])
            if sha256(path) != r["sha256"]:
                raise ValueError("诊断统计文件哈希不符")
            return parquet(path, where="WHERE factor_id=?", params=[factor.key])

        strata = data("strata")
        groups = strata.groupby("quantile").quote_return.mean()
        found.append(
            dict(
                start=request["start"],
                end=request["end"],
                stage=request["stage"],
                source=ref["sha256"],
                stats=report["summary"][factor.key],
                years=data("yearly"),
                groups=groups,
            )
        )
    return found


def style_diagnostic(settings, key):
    if key not in ("bp", "size"):
        return None
    reader = PublicationReader(settings)
    pin = local_json("config/style_cap_release_v2.json")["diagnostics"]
    root = reader.json(pin)
    summary = parquet(
        reader.file(root["outputs"]["summary"]),
        where="WHERE indicator=? AND scope='common' AND year='all'",
        params=[key],
    )
    groups = parquet(
        reader.file(root["outputs"]["quantiles"]),
        where="WHERE factor_id=? AND scope='common'",
        params=[key],
    )
    return summary, groups, pin["sha256"]
