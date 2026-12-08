"""Freeze a fresh cash account's first orders before matching against one additional published day."""

import argparse
from collections import deque
from datetime import date
import json
from pathlib import Path

import numpy as np
import pandas as pd

from sources import PublicationReader, data_api, json_new, load_settings, read_frame, read_json, sha256
from iteration import BOARDS, GATE, RULES, monthly_watches, next_gate
from portfolio import Intent, fee, venue
from prepare import AUCTION, minute_caps
from run import pins
from signals import Equities


def seal(file, value):
    if file.exists():
        if read_json(file) != value:
            raise ValueError("与已有记录不一致 " + file.name)
    else:
        json_new(file, value)


def freeze(folder, target):
    rec = read_json(folder / "receipt.json")
    asof = rec["windows"]["long"]["last"]
    if pd.Timestamp(target) != pd.Timestamp(asof) + pd.Timedelta(days=1):
        raise ValueError("本次只核对此紧邻发布日")
    paths = pins()["daily"]
    if [sha256(p) for p in paths] != rec["inputs"]["daily"]:
        raise ValueError("历史数据与主研究不同")
    manifests = [read_json(p)["months"] for p in paths]
    days = sorted(d for m in manifests[0].values() for d in m["meta"]["days"] if d <= asof)[-145:]
    next_day = dict(zip(days, [*days[1:], target]))
    cols = [
        "trade_date",
        "stock_code",
        "security_id",
        "close",
        "eligible",
        "avg_amount_20d_cny",
        "r120",
        "ep",
        "bp",
    ]
    history = deque(maxlen=101)
    anchors = {}
    gate = dict.fromkeys(BOARDS, False)
    for month in sorted({d[:7] for d in days}):
        frames = [
            read_frame(p.parent, m[month], cols).assign(board=b) for p, m, b in zip(paths, manifests, BOARDS)
        ]
        for day, f in pd.concat(frames).groupby("trade_date", sort=True):
            if day not in next_day:
                continue
            history.append(pd.Series(f.avg_amount_20d_cny.to_numpy(), index=f.security_id))
            if (
                date.fromisoformat(day).isocalendar()[:2]
                != date.fromisoformat(next_day[day]).isocalendar()[:2]
            ):
                for b in BOARDS:
                    v = f.loc[f.eligible & f.board.eq(b), "r120"].dropna()
                    gate[b] = next_gate(v, gate[b])
                    if len(v) < 20 or not 0.45 < v.gt(0).mean() < 0.55:
                        anchors[b] = day
            if day == asof:
                last = f
    if len(anchors) != 2 or days[-1] != asof:
        raise ValueError("两板开关历史不足")
    previous = {r.security_id: r for r in last.itertuples(index=False)}
    intents = {f"{rule}/{cap}": [] for rule in RULES for cap in (30000, 100000)}
    for b in BOARDS:
        bands, _ = monthly_watches(last.loc[last.board.eq(b)], history)
        for rule in RULES:
            if rule.endswith(GATE) and not gate[b]:
                continue
            for cap in (30000, 100000):
                acct = Equities("both", "new_day", rule, "minute", cap // 2)
                acct.slots = 5
                orders = acct.plan(previous, bands[rule.removesuffix(GATE)], True, False)
                for o in orders:
                    intents[f"{rule}/{cap}"].append(
                        {
                            "sid": o.sid,
                            "code": previous[o.sid].stock_code,
                            "board": b,
                            "qty": o.qty,
                            "ref": o.ref,
                            "limit": o.limit,
                        }
                    )
    record = {
        "version": rec["version"],
        "signal": asof,
        "execution": target,
        "history": rec["inputs"]["daily"],
        "gates": gate,
        "last_decisive_week": anchors,
        "intents": intents,
        "assumption": "独立现金开户。前一收盘锁定两档本金和八组规则的首日订单，买入计收盘估值，当日不卖。",
    }
    path = folder / f"orders_before_{target}.json"
    seal(path, record)
    print("冻结订单", sha256(path), "校验日前的信号开关", gate, flush=True)


def evaluate(folder, target):
    from quant_core import closing_update
    from quant_core.minute_catalog import partitions
    from quant_core.opening_auction import releases

    path = folder / f"orders_before_{target}.json"
    lock = read_json(path)
    if lock["execution"] != target or lock["version"] != read_json(folder / "receipt.json")["version"]:
        raise ValueError("独立日委托版本不同")
    settings = load_settings()
    needed = {o["code"]: o["sid"] for v in lock["intents"].values() for o in v}
    quotes_file = folder / f"inputs_for_{target}.json"
    if not quotes_file.exists():
        chosen = partitions(settings, target, target)
        if len(chosen) != 1:
            raise ValueError("新增日缺分钟分区")
        auc = data_api.read_auction(settings, day_from=target, day_to=target, verified_only=True)
        cols = ["stock_code", "security_id", "status", *AUCTION]
        selected = auc.loc[auc.stock_code.isin(needed), cols].sort_values("stock_code")
        seal(
            quotes_file,
            {
                "orders_sha": sha256(path),
                "date": target,
                "close": closing_update.latest(settings)["days"][target]["data"],
                "auction": releases(settings)[target]["ref"],
                "minutes": chosen[0]["ref"],
                "verified_auction": json.loads(selected.to_json(orient="records", double_precision=15)),
            },
        )
    inputs = read_json(quotes_file)
    if inputs["orders_sha"] != sha256(path) or inputs["date"] != target:
        raise ValueError("委托清单与次日行情不匹配")
    reader = PublicationReader(settings)
    close = data_api.read_pinned_parquet(reader.file(inputs["close"]))
    if not pd.to_datetime(close.trade_date).eq(pd.Timestamp(target)).all():
        raise ValueError("收盘日不符")
    auc = pd.DataFrame(inputs["verified_auction"], columns=["stock_code", "security_id", "status", *AUCTION])
    f = close.loc[close.stock_code.isin(needed)].copy()
    if set(f.stock_code) != set(needed) or f.stock_code.duplicated().any():
        raise ValueError("委托对象的收盘报价覆盖不完整")
    f["security_id"] = f.stock_code.map(needed)
    f["mark_ok"] = (
        f.identity_warning.eq(False)
        & f.units_verified.eq(True)
        & f.is_suspended.eq(False)
        & f.trade_status_native.astype(str).eq("0")
    ).fillna(False)
    f["is_st"] = ~f.is_st.eq(False).fillna(False)
    a = auc.loc[auc.stock_code.isin(needed), ["stock_code", "security_id", "status", *AUCTION]].copy()
    a.loc[~a.status.eq("traded"), AUCTION] = np.nan
    a.loc[a.status.eq("no_trade"), AUCTION[1:]] = 0.0
    f = f.merge(a.drop(columns="status"), on=["stock_code", "security_id"], how="left", validate="one_to_one")
    f.loc[f.auction_price.gt(0) & (f.open - f.auction_price).abs().gt(0.005), AUCTION] = np.nan
    minute_ref = inputs["minutes"]
    caps = minute_caps(reader, target, minute_ref, f)
    bars = venue(f, caps.drop(columns="trade_date"))
    audit_orders = []
    accounts = {}
    for key, orders in lock["intents"].items():
        rule, capital = key.split("/")
        cap = int(capital)
        acct = Equities("both", "new_day", rule, "minute", cap // 2)
        cash_by_board = dict.fromkeys(BOARDS, cap / 2)
        marked = 0.0
        count = 0
        for o in orders:
            bar = bars.get(o["sid"])
            aq, cq, gross, status = acct.match(Intent(o["sid"], True, o["qty"], o["ref"], o["limit"]), bar)
            qty = aq + cq
            cost = fee(gross, target, False, qty, o["sid"]) if qty else 0.0
            if qty and (bar is None or not bar.close > 0 or qty > o["qty"] or qty % 100):
                raise ValueError("成交或估值无效")
            cash_by_board[o["board"]] -= gross + cost
            if qty:
                marked += qty * bar.close
                count += 1
            audit_orders.append(
                {
                    "account": key,
                    **o,
                    "fill": qty,
                    "opening": aq,
                    "gross": gross,
                    "fee": cost,
                    "status": status,
                }
            )
        if min(cash_by_board.values()) < -0.00001:
            raise ValueError("子账户预算透支")
        cash = sum(cash_by_board.values())
        accounts[key] = {
            "orders": len(orders),
            "filled_orders": count,
            "cash": cash,
            "holding_value": marked,
            "marked_return": (cash + marked) / cap - 1,
        }
    outcome = {
        "date": target,
        "prior_orders_sha": sha256(path),
        "inputs_sha": sha256(quotes_file),
        "closing_day_sha": inputs["close"]["sha256"],
        "minute_release": minute_ref["sha256"],
        "auction_release": inputs["auction"]["sha256"],
        "requested_securities": len(needed),
        "securities_with_minute_data": int(caps.security_id.nunique()),
        "accounts": accounts,
        "fills": audit_orders,
    }
    seal(folder / f"check_{target}.json", outcome)
    for k in ("split/30000", "split_pause/30000", "shrink_pause/30000"):
        print(k, accounts[k])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("freeze", "check"))
    parser.add_argument("folder", type=Path)
    parser.add_argument("day")
    parser.add_argument("--write", required=True, action="store_true")
    args = parser.parse_args()
    (freeze if args.action == "freeze" else evaluate)(args.folder, args.day)
