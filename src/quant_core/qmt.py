"""仅封装已存在的 QMT 查询；终端依赖延迟加载。"""


def fetch_daily(stock="600000.SH", start="20250101", end="20251231"):
    try:
        from xtquant import xtdata
    except ImportError as exc:
        raise RuntimeError("当前环境缺少 xtquant；请在已配置 QMT 终端的环境运行。") from exc
    data = xtdata.get_market_data_ex(
        field_list=["open", "high", "low", "close", "volume", "amount"],
        stock_list=[stock], period="1d", start_time=start, end_time=end,
        dividend_type="none", fill_data=False,
    )
    if stock not in data or data[stock].empty:
        raise ValueError(f"QMT 未返回行情: {stock}")
    return data[stock]
