"""Read one security-day from the immutable inputs, predictions and orders of a study."""

from datetime import date
from functools import lru_cache
from pathlib import Path
import re

import duckdb
import pandas as pd

from .ml_finance_panel import FEATURE_NAMES
from .workbench_factors import active_factors

CONNECTION: dict[str, str | int | bool | float | list[str]] = {
    "threads": 2,
    "memory_limit": "384MB",
    "temp_directory": "",
    "autoload_known_extensions": False,
    "autoinstall_known_extensions": False,
}
PRICE_FACTORS = ("mom_5", "mom_10", "mom_20", "realized_vol_20", "amount_ratio_5_20")


@lru_cache(maxsize=512)
def _read_rows(path: str, digest: str, day: str, code: str, date_column: str) -> pd.DataFrame:
    # PublicationReader revalidates the digest before every cache access.
    with duckdb.connect(config=CONNECTION) as con:
        frame = con.execute(
            f"SELECT * FROM read_parquet(?) WHERE {date_column}=? AND stock_code=? LIMIT 513",
            [path, day, code],
        ).df()
    if len(frame) > 512:
        raise ValueError("单证券日记录超出明细显示上限")
    return frame


def rows(reader, ref: dict, day: str, code: str, *, orders: bool = False) -> pd.DataFrame:
    path = str(reader.file(ref))
    return _read_rows(path, ref["sha256"], day, code, "signal_date" if orders else "trade_date").copy()


def one(frame: pd.DataFrame, identity: str | None = None) -> dict:
    if len(frame) > 1:
        raise ValueError("同一证券代码和信号日对应多条记录")
    if frame.empty:
        return {}
    row = frame.iloc[0].to_dict()
    if identity is not None and row["security_id"] != identity:
        raise ValueError("冻结分区的证券身份不一致")
    return row


def month_ref(refs: list[dict], month: str) -> dict:
    matches = [ref for ref in refs if Path(ref["path"]).stem == month]
    if len(matches) != 1:
        raise ValueError("冻结来源缺少唯一的月分区")
    return matches[0]


def price_refs(reader, inputs, audit, month):
    baseline = reader.json(inputs["baseline"])
    base = reader.json(month_ref(baseline["partitions"], month))
    extra = reader.json(month_ref(reader.json(audit)["features"], month))
    if (
        base["period"] != month
        or base["acceptance"] != inputs["acceptance"]
        or baseline["acceptance"] != inputs["acceptance"]
        or extra["dependencies"]["period"] != month
        or extra["status"] != "complete"
    ):
        raise ValueError("所选量价发布的期间或验收引用冲突")
    return base["partition"], extra["partition"]


def local_sources(reader, record):
    pins = record["sources"]
    comparison = reader.json(pins["price"]["price_volume_v1"]["comparison"])
    plan = reader.json(reader.json(comparison["registration"])["plan"])
    audits = [reader.json(ref)["feature_audit"] for ref in comparison["experiments"]]
    if not audits or any(ref != audits[0] for ref in audits):
        raise ValueError("所选实验的量价输入版本不唯一")
    return plan["inputs"], audits[0], pins["finance"]


def apply_fills(values, changes, key):
    if changes.empty:
        return
    if changes[key].duplicated().any():
        raise ValueError("财务补证版本存在重复科目")
    for row in changes.to_dict("records"):
        column = FEATURE_NAMES[row[key]] if key == "factor" else row[key]
        if pd.notna(values[column]):
            raise ValueError("补缺记录与原始发布值冲突")
        values[column] = row["new_value"]


def financial_day(reader, pins, release, month, read):
    base_ref = reader.json(pins["v9"]["panel"])["months"][month]
    base = reader.json(base_ref)["outputs"]
    factors = one(read(base["model_features"]))
    money = one(read(base["financial_inputs"]))
    gaps = read(base["gap_decisions"])
    details = []

    def evidence(frame, source):
        if not frame.empty:
            details.append(frame.assign(source=source))

    evidence(read(base["component_use"]), "V9 分项凭据")
    if release == "target_recovery_v1":
        panel = reader.json(pins[release]["panel"])
        item = reader.json(reader.json(panel["outputs"]["months"])[month])
        annual = reader.json(item["dependencies"]["parent"])
        if (
            item["dependencies"]["month"] != month
            or annual["dependencies"]["v9"] != base_ref
            or annual["dependencies"]["month"] != month
        ):
            raise ValueError("财务补证引用了其他基准或月份")
        pilot = reader.json(annual["dependencies"]["pilot"])["outputs"]
        apply_fills(factors, read(pilot["profit_factor_changes"]), "factor")
        profit = read(pilot["profit_amount_updates"])
        evidence(profit, "利润 TTM 补证")
        for row in profit.itertuples():
            name = {"parent": "parent_profit_ttm_cny", "consolidated": "consolidated_profit_ttm_cny"}[
                row.family
            ]
            if pd.isna(money[name]):
                money[name] = row.new_final
        for output, label in [(annual["outputs"], "年报补证"), (item["outputs"], "定向补证")]:
            apply_fills(factors, read(output["factor_changes"]), "factor")
            amounts = read(output["amount_changes"])
            evidence(amounts, label)
            apply_fills(money, amounts, "field")
            # 年报发布显式修订过资产期初端点及对应 ROA，二者优先于旧金额。
            for name, target, key in [
                ("endpoint_revisions", money, "field"),
                ("roa_revisions", factors, "factor"),
            ]:
                if name in output:
                    revision = read(output[name])
                    evidence(revision, "年报更正")
                    for row in revision.to_dict("records"):
                        column = FEATURE_NAMES[row[key]] if key == "factor" else row[key]
                        target[column] = row["new_value"]
    elif release != "v9":
        raise ValueError("此财务发布版本没有已核验的透视读取器")
    reasons = dict(zip(gaps.get("factor", []), gaps.get("reason", [])))
    return factors, money, details, reasons


def inspect_day(reader, model, account, day, code, inputs, audit, finance=None, windows=None):
    date.fromisoformat(day)
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", code):
        raise ValueError("请输入带交易所后缀的证券代码")
    month = day[:7]
    base_ref, extra_ref = price_refs(reader, inputs, audit, month)
    base = one(rows(reader, base_ref, day, code))
    identity = base.get("security_id")

    def read(ref):
        frame = rows(reader, ref, day, code)
        if not frame.empty and (identity is None or not frame.security_id.eq(identity).all()):
            raise ValueError("证券日证据的身份与冻结 Mart 不一致")
        return frame

    result = dict(identity=identity, base=base, factors=[], money={}, evidence=[], orders=pd.DataFrame())
    if not base:
        return result
    if pd.isna(identity):
        raise ValueError("原始证券日缺少可连接的稳定身份")
    selected = model.get("factors", [])
    sources = [(base_ref, "量价 Mart"), (extra_ref, "量价扩展")]
    extra = one(read(extra_ref))
    values = base | extra
    score = pd.concat([read(ref) for ref in model["parts"][month]], ignore_index=True)
    result["score"] = one(score)
    sources.extend((ref, "预测") for ref in model["parts"][month])
    reasons = {}
    if finance is not None:
        financial, money, evidence, reasons = financial_day(reader, finance, model["release"], month, read)
        result.update(money=money, evidence=evidence)
        values.update(financial)
        sources.append((finance[model["release"]]["panel"], "财务发布"))
    if windows:
        for item in reader.json(windows):
            source = item["source"]
            if source["month"] == month and source["horizon"] == model["horizon"]:
                if source["acceptance"] != inputs["acceptance"]:
                    raise ValueError("自定义窗口验收来源不符")
                values.update(one(read(item["data"])))
                sources.append((item["data"], "自定义窗口"))
    known = {f.key: f for f in active_factors()}
    keys = list(known) if finance is not None else list(PRICE_FACTORS)
    for key in keys + [k for k in selected if k not in known]:
        f = known.get(key)
        value = values.get(FEATURE_NAMES.get(key, key))
        status = values.get("momentum_status_" + key[4:] if key.startswith("mom_") else key + "_status")
        if pd.isna(value):
            status = reasons.get(key, status)
            if pd.isna(status):
                status = "该版本未发布可用值或逐项原因"
        result["factors"].append(
            dict(
                因子=f.name if f else key,
                字段=key,
                模型选用=key in selected,
                原始值=value,
                状态="可用" if pd.notna(value) else str(status),
            )
        )
    order_ref = account["outputs"]["orders"]
    order_rows = rows(reader, order_ref, day, code, orders=True)
    if not order_rows.empty and not order_rows.security_id.eq(identity).all():
        raise ValueError("原始订单与信号证券身份不一致")
    result.update(
        orders=order_rows.sort_values(["phase", "date", "side"]),
        sources=[(label, ref["sha256"]) for ref, label in sources + [(order_ref, "原始订单")]],
    )
    return result
