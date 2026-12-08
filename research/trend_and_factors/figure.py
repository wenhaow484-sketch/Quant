"""Compare funded portfolios under the two independent execution windows."""

import argparse
import csv
from datetime import date, timedelta
import gzip
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
from matplotlib import pyplot as plt


def read(folder, names):
    keys = {
        f"both/{p}/{mode}/{rule}/100000/base/0": (p, rule)
        for p, mode in [("long", "day"), ("recent", "minute")]
        for rule in names
    }
    out = {k: [] for k in keys.values()}
    with gzip.open(folder / "nav.csv.gz", "rt", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["account"] in keys:
                out[keys[row["account"]]].append(
                    (date.fromisoformat(row["date"]), float(row["equity"]) / 10000)
                )
    for x in out.values():
        x.insert(0, (x[0][0] - timedelta(days=1), 10.0))
    return out


def draw(main, rotation, output):
    curves = read(main, ["basket"]) | read(rotation, ["split", "rotation"])
    plt.rcParams.update({"font.family": "Microsoft YaHei", "axes.unicode_minus": False})
    fig, axes = plt.subplots(2, 1, figsize=(9.2, 6.1), sharey=True)
    fig.subplots_adjust(left=0.09, right=0.97, top=0.78, bottom=0.12, hspace=0.48)
    fig.text(0.09, 0.94, "10 万元在主板和创业板的三种配置", fontsize=19, weight="bold", color="#193645")
    for idx, (phase, ax, title) in enumerate(
        zip(
            ("long", "recent"),
            axes,
            ("2021-02-02 至 2026-12-02 · 日线估算成交", "2024-10-08 至 2026-12-02 · 分钟成交量复核"),
        )
    ):
        for rule, label, color in [
            ("basket", "两板一起排名", "#0e6b68"),
            ("split", "开户时各半", "#b45b26"),
            ("rotation", "每月选较强板块", "#5655a1"),
        ]:
            xx, yy = zip(*curves[phase, rule])
            ax.plot(xx, yy, color=color, lw=1.5, label=label)
        ax.set_title(title, fontsize=11, loc="left", weight="bold", pad=7)
        ax.set_ylabel("万元", rotation=0, labelpad=14)
        ax.axhline(10, color="#859194", ls="--", lw=0.8)
        ax.grid(axis="y", alpha=0.18)
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color("#cbd3d6")
        ax.tick_params(length=0, pad=4, colors="#53656d")
        ax.margins(x=0.005)
        ax.xaxis.set_major_locator(mdates.YearLocator() if idx == 0 else mdates.MonthLocator(bymonth=(1, 7)))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y" if idx == 0 else "%Y-%m"))
    h, labels = axes[0].get_legend_handles_labels()
    fig.legend(h, labels, loc="upper left", ncol=3, frameon=False, bbox_to_anchor=(0.08, 0.915))
    fig.text(
        0.09, 0.039, "两段独立开户。交易税费和冲击已计入，期末仅计已变现资金。", fontsize=9, color="#53656d"
    )
    fig.savefig(output, dpi=145, facecolor="white")
    plt.close(fig)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("main", type=Path)
    p.add_argument("rotation", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--write", action="store_true", required=True)
    a = p.parse_args()
    draw(a.main, a.rotation, a.output)
