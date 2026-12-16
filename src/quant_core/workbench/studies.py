"""Cache identity for experiment lists. Ignore navigation writes."""

import hashlib
import json
from pathlib import Path


def _file_sig(path: Path):
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns
    except OSError:
        return None


def catalog_fingerprint(store, exit_index, factor_index):
    """计算仅覆盖实验/运行/命名与外部排名索引的轻量指纹，刻意忽略 lab_views 导航写入。"""

    digest = hashlib.sha256()
    with store.connection(write=False) as con:
        if con is not None:
            existing = {
                row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for table, sql in (
                ("lab_studies", "SELECT id, name, category FROM lab_studies ORDER BY id"),
                ("lab_runs", "SELECT id, name, model_name, state, published FROM lab_runs ORDER BY id"),
                ("lab_memberships", "SELECT run_id, study_id FROM lab_memberships ORDER BY run_id"),
                ("lab_names", "SELECT model_id, name FROM lab_names ORDER BY model_id"),
                (
                    "lab_account_names",
                    "SELECT run_id, case_index, name FROM lab_account_names ORDER BY run_id, case_index",
                ),
            ):
                if table in existing:
                    digest.update(table.encode("utf-8"))
                    for row in con.execute(sql).fetchall():
                        digest.update(repr(tuple(row)).encode("utf-8"))
    return (
        str(store.settings.warehouse.resolve()),
        str(store.db.resolve()) if store.db.exists() else str(store.db),
        digest.hexdigest(),
        _file_sig(exit_index),
        _file_sig(factor_index),
    )


def deployment_status(reader, release):
    folder = reader.file(release["deployment"]).parent / "status"
    latest = max(folder.glob("*.json"), default=None)
    if latest is None:
        return None
    status = reader.json(json.loads(latest.read_text(encoding="utf8")))
    if status["deployment"] != release["deployment"]:
        raise ValueError("前瞻状态与模型登记不符")
    return status


def publication_list(settings):
    from ..experiments.catalog import overview

    return sorted(overview(settings), key=lambda item: (item.get("created") or "", item["id"]), reverse=True)


def account_comparison(settings, entries, links):
    """Comparable records are determined by exact inputs, sample, costs and execution rules."""
    from ..experiments.catalog import load_lab
    from ..infra.hashing import fingerprint
    from ..infra.publication import PublicationReader
    from ..lab_spec import resolved
    from .accounts import metrics, benchmark_totals

    by_id = {
        item["id"]: item
        for item in entries
        if item["family"] == "lab" and item["mode"] in ("train", "replay")
    }
    allowed = {f"{key}/{case['case']}" for key, item in by_id.items() for case in item["cases"]}
    if len(links) > 4 or len(set(links)) != len(links) or not set(links) <= allowed:
        raise ValueError("只可比较至多四个不同的正式账户组")
    reader = PublicationReader(settings)
    loaded = {}
    result = []
    for link in links:
        key, number = link.split("/")
        item = by_id[key]
        if key not in loaded:
            loaded[key] = load_lab(settings, key)
        doc = loaded[key]
        case = doc["results"][int(number)]
        spec = resolved(case["spec"])
        model, acc = case["prediction"], case["account"]
        table = metrics(reader.file(acc["outputs"]["phase_metrics"]))
        if (
            table.empty
            or sorted(table.phase.tolist()) != sorted(acc["phases"])
            or table.total_return.isna().any()
        ):
            raise ValueError("账户的调仓起点、收益或样本不完整")
        benchmark = acc.get("benchmark") or {}
        excess = None
        if benchmark:
            b = benchmark_totals(reader.file(benchmark["metrics"]))
            if sorted(b.phase.tolist()) != sorted(acc["phases"]) or b.relative_return.isna().any():
                raise ValueError("账户与基准的调仓起点不一致")
            excess = float(b.relative_return.median())
        prediction_settings = {
            key: model.get(key)
            for key in (
                "fit_parameters",
                "schedule",
                "preprocessing",
                "candidate_policy",
                "score_factors",
                "control_salt",
            )
        }
        assumptions = dict(
            start=acc["start"],
            end=acc["end"],
            phases=acc["phases"],
            inputs=item["inputs"],
            benchmark=benchmark.get("code"),
            benchmark_source=benchmark.get("source"),
            fees=spec["fees"],
            segments=spec["segments"],
            stamp_policy=spec["stamp_policy"],
            algorithm=spec["algorithm"] if spec["mode"] == "train" else model.get("algorithm"),
            implementation=item.get("implementation"),
            horizon=model["horizon"],
            finance=model.get("release"),
            factor_set=model.get("factors", []),
            prediction_settings=prediction_settings,
            account=acc["contract"],
        )
        result.append(
            dict(
                id=link,
                name=spec["name"],
                number=int(number) + 1,
                model=model["id"],
                prediction=fingerprint(model["parts"]),
                source=item["publication"]["sha256"],
                level=item["level"],
                horizon=model["horizon"],
                factors=model.get("factors", []),
                parameters=item["cases"][int(number)]["hypothesis"],
                finance=model.get("release"),
                assumptions=assumptions,
                excess=excess,
                median=float(table.total_return.median()),
                worst=float(table.total_return.min()),
                best=float(table.total_return.max()),
                drawdown=float(table.max_drawdown.median()),
                turnover=float(table.turnover.median()),
                capacity=capacity_label(acc["contract"]),
            )
        )
    return result


def capacity_label(contract):
    if contract.get("fill_policy") == "daily_open_quote_all_or_none":
        return "开盘报价模拟，竞价容量未核验"
    return "缺少可核验的成交容量证据"
