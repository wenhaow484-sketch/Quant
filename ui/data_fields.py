"""Search the registered table contracts and financial feature definitions in the workbench."""
import streamlit as st

from quant_core.schemas import SCHEMAS
from quant_core.workbench_factors import factors_for_version
from ui.closing_quality import FIELDS as PRICE_LABELS
from ui.report_sources import current_finance_version


DOMAIN_NAMES = {
    "ths_indices": "同花顺板块与指数",
    "daily": "日线", "opening_auction": "开盘竞价", "minute_bars": "1 分钟线",
    "lhb": "龙虎榜", "finance": "财务与估值",
}
FINANCE_TABLE = "财务特征面板"
VALUATION_COLUMNS = {"market_cap_cny", "ep", "bp"}
LABELS = {
    **PRICE_LABELS,
    "trade_date": "交易日", "stock_code": "股票代码", "security_id": "证券身份",
    "version": "发布版本", "received_at": "回包接收时间", "source": "数据来源",
    "available_at": "信息可得时刻", "provider_available_at": "供应商可用时刻",
    "auction_price": "竞价成交价（元/股）", "auction_volume_shares": "竞价成交量（股）",
    "auction_amount_cny": "竞价成交额（元）", "amount_basis": "金额来源或计算口径",
    "price_basis": "价格口径", "verification_status": "核验状态", "status": "记录状态",
    "raw_sha256": "原始回包指纹", "bar_time": "分钟时间（北京时间）",
    "adjustment": "复权方式", "num_trades": "成交笔数", "units_verified": "单位已核实",
    "identity_warning": "证券身份提示", "event_id": "上榜事件编号",
}


def schema_catalog_rows(table_name: str, *, query: str = "") -> list[dict[str, str]]:
    """Read registered field names, physical types, nullability and enumerations."""
    table = SCHEMAS[table_name]
    labels = LABELS
    if table.domain == "lhb":
        from ui.lhb_quality import LABEL as lhb_labels
        labels = labels | lhb_labels
    needle = query.strip().casefold()
    rows = []
    for col in table.columns:
        row = {"字段名": col.name, "含义 / 单位": col.description or labels.get(col.name, "—"),
               "DuckDB 类型": col.duckdb_type, "可为空": "是" if col.nullable else "否（必填）",
               "合法枚举 / 约束": " / ".join(col.allowed_values) or "—"}
        if needle in " ".join(row.values()).casefold():
            rows.append(row)
    return rows


def _tables(domain):
    schema_domain = "closing_update" if domain in ("daily", "finance") else domain
    names = [name for name, table in SCHEMAS.items() if not domain or table.domain == schema_domain]
    if domain in (None, "finance"):
        names.append(FINANCE_TABLE)
    return names


def _rows(table_name, domain):
    if table_name == FINANCE_TABLE:
        return [{"数据域": DOMAIN_NAMES["finance"], "逻辑表": table_name, "字段名": factor.column,
                 "含义 / 单位": f"{factor.name}（{factor.unit}）", "定义": factor.formula,
                 "版本": factor.version}
                for factor in factors_for_version(current_finance_version()) if factor.source == "finance"]
    table = SCHEMAS[table_name]
    domain_key = "daily" if table.domain == "closing_update" else table.domain
    label = DOMAIN_NAMES.get(domain_key, domain_key)
    rows = schema_catalog_rows(table_name)
    if domain == "finance":
        rows = [row for row in rows if row["字段名"] in VALUATION_COLUMNS]
    return [{"数据域": label, "逻辑表": table_name, **row} for row in rows]


def render_field_dictionary(domain=None):
    """The optional domain filters from the same dictionary used by the homepage."""
    scope = domain or "all"
    table_names = _tables(domain)
    left, right = st.columns([1, 1.4])
    choice = left.selectbox("查看逻辑表", ["全部表", *table_names], key=f"fields_table_{scope}")
    text = right.text_input("搜索字段", placeholder="中文、字段名、单位或类型", key=f"fields_query_{scope}")
    if choice in SCHEMAS:
        table = SCHEMAS[choice]
        st.caption(f"{table.description}　主键 {' / '.join(table.primary_key)}　·　{table.pit_clock}")
    if domain == "finance":
        st.caption("财务特征来自对应版本的因子定义。日线估值字段来自收盘发布。")
    needle = text.strip().casefold()
    rows = [row for name in (table_names if choice == "全部表" else [choice])
            for row in _rows(name, domain) if needle in " ".join(row.values()).casefold()]
    if rows:
        st.dataframe(rows, hide_index=True, width="stretch")
    else:
        st.info("没有匹配的字段。")
