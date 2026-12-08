"""Replay the published low-turnover-amount account and check smaller order sizes."""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from quant_core import data_api
from quant_core.capacity_inputs import KIND
from quant_core.capacity_portfolio import PortfolioConfig, simulate_capacity_portfolio
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.lake import json_new, sha256
from quant_core.published_experiments import PublicationReader
from quant_core.universe_rules import UniverseFilterConfig, eligible_universe


RELEASE_SHA = "397df07f71e4a10a03658d4b05a6e72b430f1a72c8b4848c9375b6a46892955b"
ACCOUNT = "low_amount_top4_auction_cap_small"
KEYS = ["security_id", "trade_date"]
FLAGS = ["stock_code", "entry_candidate", "is_st", "is_suspended", "identity_warning",
         "units_verified", "trade_status_native"]


def ranked_panel(settings, reader, inputs):
    months = inputs["months"]
    entries = reader.json(inputs["market"])["months"]
    paths = {m: reader.file(entries[m]["data"]) for m in months}
    univ = UniverseFilterConfig(min_listed_sessions=0, min_avg_amount_20d_cny=None)
    pieces = []
    for path in paths.values():
        frame = data_api.read_pinned_parquet(path, columns=[*KEYS, *FLAGS, "amount_cny"])
        frame["eligible"] = eligible_universe(frame, univ)
        pieces.append(frame[[*KEYS, "amount_cny", "eligible"]])
    ranks = pd.concat(pieces, ignore_index=True).sort_values(KEYS).reset_index(drop=True)
    pieces.clear()
    ranks["avg_amount_20d_cny"] = (ranks.groupby("security_id")["amount_cny"]
                                      .rolling(20, min_periods=20).mean().droplevel(0))
    valid = ranks.loc[ranks.eligible & ranks.avg_amount_20d_cny.gt(0)]
    # Four slots can only admit or retain a member of the daily top four. Keep ties as well.
    position = valid.groupby("trade_date")["avg_amount_20d_cny"].rank(method="min")
    codes = set(valid.loc[position.le(4), "security_id"])
    prior_amount = ranks.loc[ranks.security_id.isin(codes), [*KEYS, "avg_amount_20d_cny"]]
    del valid, position, ranks
    for month, path in paths.items():
        df = data_api.read_pinned_parquet(path, columns=[*KEYS, *FLAGS, "open", "close", "open_post",
                                                          "close_post", "post_chain", "amount_cny"])
        df = df.loc[df.security_id.isin(codes)].copy()
        df = df.merge(prior_amount, on=KEYS, validate="one_to_one")
        df["trade_date"] = pd.to_datetime(df.trade_date).dt.strftime("%Y-%m-%d")
        refs = {day: ref for day, ref in inputs["auction"].items() if day.startswith(month)}
        auction = data_api.read_pinned_auction_capacity(settings, refs)
        pieces.append(df.merge(auction, on=KEYS, how="left", validate="one_to_one"))
    panel = pd.concat(pieces, ignore_index=True).sort_values(KEYS).reset_index(drop=True)
    grp = panel.groupby("security_id", sort=False)
    panel["prev_close"] = grp["close"].shift(1)
    panel["avg_auction_20d_cny"] = grp["auction_amount_cny"].rolling(20, min_periods=5).mean().droplevel(0)
    panel["auction_verified"] = panel.auction_verified.eq(True)
    panel["low_amount"] = -np.log(panel.avg_amount_20d_cny.where(panel.avg_amount_20d_cny.gt(0)))
    return panel.loc[panel.trade_date.ge(months[1] + "-01")].copy()


def describe(account, capital):
    nav = account["nav"].set_index("date").sort_index()
    daily = nav.equity.pct_change()
    daily.iloc[0] = nav.equity.iloc[0] / capital - 1
    dates = {date: idx for idx, date in enumerate(nav.index)}
    filled = account["orders"].loc[account["orders"].status.eq("simulated")]
    durations = []
    for _, orders in filled.groupby("security_id"):
        last_entry = None
        for order in orders.itertuples():
            if order.side == "buy":
                last_entry = dates[order.date]
            elif last_entry is not None:
                durations.append(dates[order.date] - last_entry)
                last_entry = None
    intervals = [("2021-02-01", "2023-12-31"), ("2024-01-01", "2026-10-30"),
                 ("2025-09-01", "2026-10-30")]
    return {"net_return": account["summary"]["net_return"], "annualized": account["summary"]["annualized_return"],
            "cash_weight": account["summary"]["mean_cash_weight"], "max_drawdown": account["summary"]["max_drawdown"],
            "fills": len(filled), "buys": int(filled.side.eq("buy").sum()), "pairs_to_first_sell": len(durations),
            "median_sessions_to_first_sell": float(np.median(durations)) if durations else None,
            "annual": (1 + daily).groupby(nav.index.str[:4]).prod().sub(1).to_dict(),
            "periods": {start + ".." + end: float((1 + daily.loc[start:end]).prod() - 1) for start, end in intervals}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="将只读重放的汇总保存到项目研究输出")
    args = parser.parse_args()
    settings = load_settings()
    reader = PublicationReader(settings)
    release = reader.json({"path": f"reports/{KIND}/releases/{RELEASE_SHA}.json", "sha256": RELEASE_SHA})
    cfg = PortfolioConfig(**next(x for x in release["configurations"] if x["name"] == ACCOUNT))
    panel = ranked_panel(settings, reader, reader.json(release["inputs"]))
    original = simulate_capacity_portfolio(panel, cfg)
    frozen = pd.DataFrame(release["nav_curves"][ACCOUNT]).set_index("date").nav
    nav = original["nav"].set_index("date").equity / cfg.initial_cash
    if not frozen.index.equals(nav.index) or float((frozen-nav).abs().max()) > 0.00000501:
        raise ValueError("原账户逐日净值与冻结发布不一致")
    old_summary = next(p for p in release["portfolios"] if p["name"] == ACCOUNT)
    if old_summary["filled_orders"] != original["summary"]["filled_orders"]:
        raise ValueError("原账户模拟成交笔数与冻结发布不一致")
    tighter = replace(cfg, daily_cap_rate=.001, causal_auction_cap_rate=.01,
                      execution_auction_cap_rate=.01, commission_rate=.0003)
    strict = simulate_capacity_portfolio(panel, tighter)
    result = {"publication": RELEASE_SHA, "code_sha256": sha256(Path(__file__)), "nav_days_reproduced": len(nav),
              "original": describe(original, cfg.initial_cash), "one_percent": describe(strict, cfg.initial_cash)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.write:
        path = PROJECT_ROOT / "outputs" / "short_term_top4" / (result["code_sha256"][:16] + ".json")
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            json_new(path, result)
        elif json.loads(path.read_text(encoding="utf-8")) != result:
            raise ValueError("同版本已有不同统计结果")
        print(path)


if __name__ == "__main__":
    main()
