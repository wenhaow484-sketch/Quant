"""Plot three independently funded portfolios from the audited daily account balances."""

import argparse
import csv
from datetime import date, timedelta
import gzip
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
from matplotlib import pyplot as plt


def draw(folder, *, moving_averages=False):
    rules = {
        "split": ("原各半", "#667982"),
        "split_pause": ("弱市暂停买入", "#096f63"),
        "shrink_pause": ("缩量优先＋弱市暂停买入", "#b15b22"),
    }
    if moving_averages:
        rules = {
            "split": ("原各半", "#667982"),
            "ma200_pause": ("破 200 日线暂停买入", "#096f63"),
            "ma200_exit": ("破 200 日线卖出", "#b15b22"),
        }
    keys = {
        f"both/{phase}/{mode}/{rule}/30000/base/0": (phase, rule)
        for phase, mode in (("long", "day"), ("recent", "minute"))
        for rule in rules
    }
    curves = {v: [] for v in keys.values()}
    with gzip.open(folder / "nav.csv.gz", "rt", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["account"] in keys:
                curves[keys[row["account"]]].append(
                    (date.fromisoformat(row["date"]), float(row["equity"]) / 10000)
                )
    plt.rcParams.update({"font.family": "Microsoft YaHei", "axes.unicode_minus": False})
    fig, panels = plt.subplots(2, 1, figsize=(8.5, 6.2))
    fig.subplots_adjust(left=0.1, right=0.96, top=0.79, bottom=0.13, hspace=0.63)
    title = "3 万元账户如何应对板块跌破均线" if moving_averages else "3 万元账户的两次独立回测"
    fig.text(0.1, 0.94, title, fontsize=19, weight="bold", color="#203640")
    for i, (phase, ax) in enumerate(zip(("long", "recent"), panels)):
        for rule, (label, color) in rules.items():
            series = curves[phase, rule]
            first = series[0][0]
            xx, yy = zip(*[(first - timedelta(days=1), 3.0), *series])
            ax.plot(xx, yy, color=color, lw=1.5, label=label)
        ax.set_title(
            f"{first} 至 {xx[-1]}　·　" + ("日线估算成交" if i == 0 else "分钟成交量复核"),
            loc="left",
            fontsize=11,
        )
        ax.axhline(3, c="#8c9ca0", ls="--", lw=0.7)
        ax.set_ylabel("万元", rotation=0, labelpad=17)
        ax.grid(axis="y", alpha=0.2)
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color("#bac6c7")
        ax.tick_params(length=0, pad=4)
        ax.margins(x=0.005)
        ax.xaxis.set_major_locator(mdates.YearLocator() if i == 0 else mdates.MonthLocator(bymonth=(1, 7)))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y" if i == 0 else "%Y-%m"))
    handles, labels = panels[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper left", bbox_to_anchor=(0.09, 0.91), ncol=3, frameon=False)
    fig.text(
        0.1, 0.04, "两段均从现金开户，含税费和交易冲击，期末仅计已变现资金。", fontsize=9, color="#576a72"
    )
    filename = "ma200_30000.png" if moving_averages else "capital_30000.png"
    fig.savefig(folder / filename, dpi=145, facecolor="white")
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--write", required=True, action="store_true")
    parser.add_argument("--moving-averages", action="store_true")
    args = parser.parse_args()
    draw(args.folder, moving_averages=args.moving_averages)
