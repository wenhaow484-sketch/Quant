"""Search the registered table contracts and financial feature definitions in the workbench."""
import streamlit as st

from quant_core.schemas import SCHEMAS
from quant_core.workbench_factors import factors_for_version
from quant_core.workbench.reports import current_finance_version


DOMAIN_NAMES = {
    "ths_indices": "同花顺板块与指数",
    "daily": "日线", "opening_auction": "开盘竞价", "minute_bars": "1 分钟线",
    "lhb": "龙虎榜", "finance": "财务与估值",
}
FINANCE_TABLE = "财务特征面板"
VALUATION_COLUMNS = {"market_cap_cny", "ep", "bp"}
def schema_catalog_rows(table_name: str, *, query: str = "") -> list[dict[str, str]]:
    """Read registered field names, physical types, nullability and enumerations."""
    table = SCHEMAS[table_name]
    needle = query.strip().casefold()
    rows = []
    for col in table.columns:
        row = {"字段名": col.name, "含义 / 单位": col.description,
               "DuckDB 类型": col.duckdb_type, "可为空": "是" if col.nullable else "否（必填）",
               "合法枚举 / 约束": " / ".join(col.allowed_values) or "—"}
        if needle in " ".join(row.values()).casefold():
            rows.append(row)
    return rows


def _tables(domain):
    schema_domain = "closing_update" if domain == "daily" else domain
    names = [name for name, table in SCHEMAS.items() if not domain or table.domain == schema_domain]
    if domain == "finance":
        names.append("closing_daily")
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
    if domain == "finance" and table_name == "closing_daily":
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
