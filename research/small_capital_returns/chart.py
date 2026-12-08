"""Draw the two funded low-turnover portfolios on the same CNY scale."""
import argparse
import csv
from datetime import date, timedelta
import gzip
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib import font_manager, ticker


def curves(folder, rule):
    keys = {f"long/day/{rule}/100000/base/0": "long", f"recent/minute/{rule}/100000/base/0": "recent"}
    pts = {k: [] for k in keys.values()}
    with gzip.open(folder / "nav.csv.gz", "rt", encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            if row["account"] in keys:
                pts[keys[row["account"]]].append((date.fromisoformat(row["date"]), float(row["equity"]) / 10000))
    for items in pts.values():
        items.insert(0, (items[0][0] - timedelta(days=1), 10.))
    return pts


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("initial", type=Path)
    p.add_argument("basket", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--write", action="store_true", required=True)
    args = p.parse_args()
    font = next((s for s in ("Microsoft YaHei", "Noto Sans CJK SC", "SimHei")
                 if any(f.name == s for f in font_manager.fontManager.ttflist)), "sans-serif")
    plt.rcParams.update({"font.family": font, "axes.unicode_minus": False, "font.size": 10})
    a, b = curves(args.initial, "quiet"), curves(args.basket, "basket")
    fig, axes = plt.subplots(2, 1, sharey=True, figsize=(9, 5.9))
    fig.subplots_adjust(left=.085, right=.95, top=.8, bottom=.13, hspace=.52)
    fig.text(.085, .944, "10 万元买低成交额股票，账户走出了两条路", size=18, weight="bold", color="#172e38")
    for i, (panel, ax, title) in enumerate(zip(("long", "recent"), axes, ("近六年 · 全天成交量由日线推算", "最近 525 个交易日 · 逐分钟复核成交量"))):
        for datapoints, label, c in ((a[panel], "冷门四只", "#176d73"), (b[panel], "分散十只", "#a95327")):
            days, amounts = zip(*datapoints)
            ax.plot(days, amounts, lw=1.55, label=label, color=c)
        ax.axhline(10, color="#7c8990", ls="--", lw=.8, zorder=0)
        ax.set_title(title, fontsize=11, weight="bold", loc="left", color="#243740", pad=5)
        ax.set_ylabel("万元", rotation=0, labelpad=12, fontsize=9, color="#58666e")
        ax.yaxis.set_major_locator(ticker.MaxNLocator(nbins=5, integer=True))
        ax.xaxis.set_major_locator(mdates.YearLocator() if i == 0 else mdates.MonthLocator(bymonth=(1, 7)))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y" if i == 0 else "%Y-%m"))
        ax.grid(axis="y", alpha=.2)
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color("#cbd3d7")
        ax.tick_params(colors="#596971", length=0, pad=4)
        ax.margins(x=.007)
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper left", bbox_to_anchor=(.077, .921), ncol=2, frameon=False, fontsize=10)
    fig.text(.085, .043, "两段各自从 10 万元起步。计入交易费用，期末只计已卖出到账的现金。", fontsize=9, color="#596971")
    args.output.parent.mkdir(exist_ok=True, parents=True)
    fig.savefig(args.output, dpi=145, facecolor="white")
    plt.close(fig)


if __name__ == "__main__":
    main()
