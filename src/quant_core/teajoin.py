"""通过 TeaJoin 的 Tushare 兼容 HTTP 接口核验一个龙虎榜样本。"""

import json
from datetime import date
import re
import time
import tomllib

import requests

from .config import resolve_config_path
from .http_guard import HttpGuardError, new_guarded_session, read_bounded_body, validate_https_url

GATEWAY = "https://teajoin.com/"
ALLOWED_HOSTS = ("teajoin.com",)
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
SAMPLE = {"trade_date": "20250102", "ts_code": "001314.SZ"}
SAMPLE_FIELDS = {
    "top_list": ("trade_date", "ts_code", "reason"),
    "top_inst": ("trade_date", "ts_code", "exalter", "side", "buy", "sell", "reason"),
}
LHB_FIELDS = {
    "top_list": (
        "trade_date",
        "ts_code",
        "name",
        "close",
        "pct_change",
        "turnover_rate",
        "amount",
        "l_sell",
        "l_buy",
        "l_amount",
        "net_amount",
        "net_rate",
        "amount_rate",
        "float_values",
        "reason",
    ),
    "top_inst": (
        "trade_date",
        "ts_code",
        "exalter",
        "side",
        "buy",
        "buy_rate",
        "sell",
        "sell_rate",
        "net_buy",
        "reason",
    ),
}


def configured_token(config=None):
    with resolve_config_path(config).open("rb") as handle:
        token = tomllib.load(handle).get("teajoin", {}).get("token", "")
    if not isinstance(token, str):
        raise ValueError("local.toml 中的 teajoin.token 需要用双引号括起来")
    return token.strip()


def lhb_rows(token, method, trade_date, symbol=None, *, fields=None):
    if not token:
        raise ValueError("请先在本机 local.toml 的 [teajoin] 中填写 token")
    if method not in LHB_FIELDS:
        raise ValueError("请选择 top_list 或 top_inst")
    params = {"trade_date": date.fromisoformat(trade_date).strftime("%Y%m%d")}
    if symbol:
        symbol = symbol.strip().upper()
        if not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", symbol):
            raise ValueError("股票代码示例为 001314.SZ")
        params["ts_code"] = symbol
    fields = fields or LHB_FIELDS[method]
    if not {"trade_date", "ts_code"} <= set(fields) <= set(LHB_FIELDS[method]) or len(set(fields)) != len(
        fields
    ):
        raise ValueError("请求字段不适用于该龙虎榜接口")
    payload = dict(api_name=method, token=token, params=params, fields=",".join(fields))
    url = validate_https_url(GATEWAY, allowed_hosts=ALLOWED_HOSTS)
    try:
        with new_guarded_session() as session:
            with session.post(
                url, json=payload, timeout=(8, 25), stream=True, allow_redirects=False
            ) as response:
                if response.status_code != 200:
                    raise ValueError(f"TeaJoin 返回 HTTP {response.status_code}，请核对套餐状态和权限")
                body = read_bounded_body(response, max_bytes=MAX_RESPONSE_BYTES, secrets=(token,))
    except HttpGuardError as exc:
        raise ValueError(str(exc)) from None
    except requests.RequestException:
        raise ValueError("连接 TeaJoin 失败，请检查网络及证书") from None
    try:
        reply = json.loads(body)
    except (ValueError, UnicodeError):
        raise ValueError("TeaJoin 响应不是有效的 JSON") from None
    if not isinstance(reply, dict) or str(reply.get("code")) != "0":
        code = str(reply.get("code", "")) if isinstance(reply, dict) else ""
        if not (code.lstrip("-").isdigit() and len(code) <= 9):
            code = "未知"
        raise ValueError(f"{method} 业务返回码 {code}，请核对 Key、套餐权限和限频")
    data = reply.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError(f"{method} 缺少数据表")
    columns = data.get("fields")
    if not isinstance(columns, list) or set(columns) != set(fields) or len(columns) != len(fields):
        raise ValueError(f"{method} 返回字段与请求不同")
    rows = []
    for item in data["items"]:
        if not isinstance(item, list) or len(item) != len(columns):
            raise ValueError(f"{method} 返回列数有误")
        row = dict(zip(columns, item))
        if any(row[k] != v for k, v in params.items()):
            raise ValueError(f"{method} 返回了其他股票或日期")
        rows.append(row)
    return rows


def probe(token):
    if not token:
        raise ValueError("请先在本机 local.toml 的 [teajoin] 中填写 token")
    result = {}
    for method in SAMPLE_FIELDS:
        if result:
            time.sleep(0.3)
        rows = lhb_rows(token, method, SAMPLE["trade_date"], SAMPLE["ts_code"], fields=SAMPLE_FIELDS[method])
        result[method] = dict(
            rows=len(rows),
            reasons=len({r["reason"] for r in rows if r["reason"]}),
            state="有样本" if rows else "空回，样本待核",
        )
    return dict(sample=SAMPLE, interfaces=result)
