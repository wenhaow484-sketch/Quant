"""「数据与运维」交互式 Plotly 图表构建器（纯内存只读，遵循工作台浅绿米白视觉主题）。"""

from __future__ import annotations

import calendar
from datetime import date
from typing import Any

import plotly.graph_objects as go

THEME_BG = "rgba(0,0,0,0)"
TEXT_COLOR = "#21372e"
GRID_COLOR = "rgba(33, 55, 46, 0.10)"
FONT_FAMILY = "Inter, 'Microsoft YaHei UI', 'PingFang SC', sans-serif"

CHART_CONFIG: dict[str, Any] = {
    "displaylogo": False,
    "modeBarButtonsToRemove": ["lasso2d", "select2d", "autoScale2d"],
}

DOMAIN_META: dict[str, tuple[str, str]] = {
    "historical_daily": ("历史日线归档（整月）", "#176452"),
    "closing_daily": ("盘后日线（当月增量）", "#2f8f73"),
    "opening_auction": ("开盘集合竞价（09:25）", "#0f766e"),
    "minute_bars": ("1 分钟行情（回补中）", "#c97a16"),
    "lhb": ("龙虎榜（事件/席位）", "#3b6ea5"),
    "financial_pit": ("PIT 财务主区（v9+/v10）", "#4a7c59"),
    "early_financial": ("早期财务三表底稿", "#7c9a8b"),
}

LEGACY_GROUP_LABELS: dict[str, str] = {
    "legacy_monthly_market": "历史封存 · 月度行情库",
    "legacy_cross_month_mart": "历史封存 · 跨月桥接库",
    "legacy_early_window_bridges": "历史封存 · 早期窗口桥接",
    "legacy_history_schedulers": "历史封存 · 调度记录库",
    "legacy_other_campaigns": "历史封存 · 专项战役库",
}

ACTIVE_DOMAIN_LABELS: dict[str, str] = {
    "api_control": "活跃域 · API 限流账本",
    "closing_quotes": "活跃域 · 盘后收盘行情",
    "minute_bars": "活跃域 · 1 分钟行情",
    "opening_auction": "活跃域 · 开盘集合竞价",
    "lhb": "活跃域 · 龙虎榜",
    "forward_receipts": "活跃域 · 前瞻回执",
}


def _parse_bound(raw: str | None, *, end: bool = False) -> date | None:
    if not raw:
        return None
    text = str(raw).strip()
    if len(text) == 7 and text[4] == "-":
        year, month = int(text[:4]), int(text[5:7])
        last_day = calendar.monthrange(year, month)[1] if end else 1
        return date(year, month, last_day)
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def build_asset_timeline_figure(datasets: dict[str, dict[str, Any]]) -> go.Figure | None:
    """构建全库数据资产时间轴甘特图（2012–2026），直观区分整月归档与当月增量。"""
    entries: list[dict[str, Any]] = []
    for key, meta in datasets.items():
        if not meta or not meta.get("available"):
            continue
        start_raw = meta.get("first_day") or meta.get("first_month")
        end_raw = meta.get("latest_day") or meta.get("latest_month")
        start_dt = _parse_bound(start_raw, end=False)
        end_dt = _parse_bound(end_raw, end=True)
        if start_dt is None or end_dt is None:
            continue
        span_days = max((end_dt - start_dt).days + 1, 18)
        label, color = DOMAIN_META.get(key, (key, "#176452"))
        if meta.get("sessions"):
            scale_text = f"{int(meta['sessions']):,} 个交易日"
        elif meta.get("months"):
            scale_text = f"{int(meta['months']):,} 个月"
        else:
            scale_text = str(meta.get("latest_version") or "已就绪")
        entries.append(
            {
                "label": label,
                "color": color,
                "start_ms": start_dt.isoformat(),
                "duration_ms": span_days * 86_400_000,
                "range_text": f"{start_raw} → {end_raw}",
                "scale_text": scale_text,
                "reader": str(meta.get("reader") or "—"),
            }
        )
    if not entries:
        return None

    # 顶部展示最核心的日线数据，按声明顺序自上而下排布
    ordered = list(reversed(entries))
    fig = go.Figure()
    for item in ordered:
        fig.add_trace(
            go.Bar(
                orientation="h",
                y=[item["label"]],
                x=[item["duration_ms"]],
                base=[item["start_ms"]],
                marker=dict(color=item["color"], line=dict(width=0), opacity=0.92),
                width=0.56,
                text=[f" {item['scale_text']}"],
                textposition="outside",
                textfont=dict(size=11, color=TEXT_COLOR, family=FONT_FAMILY),
                cliponaxis=False,
                hovertemplate=(
                    f"<b>{item['label']}</b><br>"
                    f"覆盖区间：{item['range_text']}<br>"
                    f"数据规模：{item['scale_text']}<br>"
                    f"读入口：<code>{item['reader']}</code>"
                    "<extra></extra>"
                ),
                showlegend=False,
            )
        )

    fig.update_layout(
        title=dict(
            text="全库数据资产时间轴覆盖（2012 – 2026）",
            font=dict(size=14, color=TEXT_COLOR, family=FONT_FAMILY),
            x=0,
            xanchor="left",
        ),
        xaxis=dict(
            type="date",
            showgrid=True,
            gridcolor=GRID_COLOR,
            tickfont=dict(size=11, color=TEXT_COLOR, family=FONT_FAMILY),
            rangeselector=dict(
                buttons=[
                    dict(count=2, label="近2年", step="year", stepmode="backward"),
                    dict(count=6, label="近6年", step="year", stepmode="backward"),
                    dict(step="all", label="全历史"),
                ],
                bgcolor="#edf1e8",
                activecolor="#176452",
                font=dict(size=11),
            ),
        ),
        yaxis=dict(
            automargin=True,
            tickfont=dict(size=12, color=TEXT_COLOR, family=FONT_FAMILY),
        ),
        barmode="overlay",
        height=max(290, 42 * len(ordered) + 88),
        margin=dict(l=12, r=92, t=58, b=28),
        paper_bgcolor=THEME_BG,
        plot_bgcolor=THEME_BG,
        font=dict(family=FONT_FAMILY, color=TEXT_COLOR),
    )
    return fig


def build_storage_distribution_figure(audit: dict[str, Any]) -> go.Figure | None:
    """构建目录库体量分布环形图（活跃域库 vs 历史封存分组）。"""
    active_dbs = audit.get("active_domains") or {}
    legacy_groups = audit.get("legacy_groups") or {}
    if not active_dbs and not legacy_groups:
        return None

    slices: list[tuple[str, float, int, str]] = []
    for domain, info in active_dbs.items():
        mb = float(info.get("size_bytes", 0)) / (1024 * 1024)
        if mb > 0:
            slices.append((ACTIVE_DOMAIN_LABELS.get(domain, f"活跃域 · {domain}"), mb, 1, "#176452"))
    legacy_palette = ("#8aa399", "#a3b8ae", "#bccdc4", "#d1ddd6", "#e0e7e3")
    for idx, (group, info) in enumerate(
        sorted(legacy_groups.items(), key=lambda kv: -int(kv[1].get("size_bytes", 0)))
    ):
        mb = float(info.get("size_bytes", 0)) / (1024 * 1024)
        cnt = int(info.get("count", 0))
        if mb > 0:
            slices.append(
                (
                    LEGACY_GROUP_LABELS.get(group, f"历史封存 · {group}"),
                    mb,
                    cnt,
                    legacy_palette[idx % len(legacy_palette)],
                )
            )
    if not slices:
        return None

    slices.sort(key=lambda item: -item[1])
    total_gib = sum(s[1] for s in slices) / 1024.0
    fig = go.Figure(
        data=[
            go.Pie(
                labels=[s[0] for s in slices],
                values=[round(s[1], 2) for s in slices],
                customdata=[[s[2]] for s in slices],
                hole=0.56,
                marker=dict(colors=[s[3] for s in slices], line=dict(color="#f9f8f4", width=1.5)),
                textinfo="percent",
                textposition="inside",
                insidetextorientation="horizontal",
                hovertemplate=(
                    "<b>%{label}</b><br>"
                    "占用体量：%{value:,.1f} MB（%{percent}）<br>"
                    "目录库文件数：%{customdata[0]:,} 个"
                    "<extra></extra>"
                ),
            )
        ]
    )
    fig.update_layout(
        title=dict(
            text="目录库存储体量分布",
            font=dict(size=14, color=TEXT_COLOR, family=FONT_FAMILY),
            x=0,
            xanchor="left",
        ),
        annotations=[
            dict(
                text=f"<b>{total_gib:.2f} GiB</b><br><span style='font-size:11px'>总目录库</span>",
                x=0.5,
                y=0.5,
                showarrow=False,
                font=dict(size=13, color=TEXT_COLOR, family=FONT_FAMILY),
            )
        ],
        showlegend=True,
        legend=dict(
            orientation="h",
            yanchor="top",
            y=-0.06,
            xanchor="center",
            x=0.5,
            font=dict(size=10, color=TEXT_COLOR, family=FONT_FAMILY),
        ),
        height=350,
        margin=dict(l=8, r=8, t=48, b=68),
        paper_bgcolor=THEME_BG,
        plot_bgcolor=THEME_BG,
        font=dict(family=FONT_FAMILY, color=TEXT_COLOR),
    )
    return fig


def build_auction_monthly_figure(monthly_rows: list[dict[str, Any]]) -> go.Figure | None:
    """构建 2020–2026 开盘集合竞价月度核准结构与覆盖率双轴交互图。"""
    if not monthly_rows:
        return None

    months = [r["month"] for r in monthly_rows]
    traded = [int(r["verified_traded"]) for r in monthly_rows]
    no_trade = [int(r["verified_no_trade"]) for r in monthly_rows]
    flagged = [int(r["flagged"]) for r in monthly_rows]
    ratios = [round(float(r["verified_ratio"]) * 100.0, 2) for r in monthly_rows]
    days = [int(r["days"]) for r in monthly_rows]

    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            name="独立核准 · 有成交",
            x=months,
            y=traded,
            customdata=days,
            marker_color="#176452",
            hovertemplate="核准有成交：%{y:,} 行（当月 %{customdata} 个交易日）<extra></extra>",
        )
    )
    fig.add_trace(
        go.Bar(
            name="独立核准 · 零成交",
            x=months,
            y=no_trade,
            marker_color="#78b09a",
            hovertemplate="核准零成交：%{y:,} 行<extra></extra>",
        )
    )
    fig.add_trace(
        go.Bar(
            name="标缺 / 停牌不可得",
            x=months,
            y=flagged,
            marker_color="#d98a2b",
            hovertemplate="标缺/停牌：%{y:,} 行<extra></extra>",
        )
    )
    fig.add_trace(
        go.Scatter(
            name="独立核准覆盖率 (%)",
            x=months,
            y=ratios,
            yaxis="y2",
            mode="lines+markers",
            line=dict(color="#1d4ed8", width=2),
            marker=dict(size=4, color="#1d4ed8"),
            hovertemplate="独立核准率：%{y:.2f}%<extra></extra>",
        )
    )

    min_ratio = min(ratios) if ratios else 95.0
    y2_floor = max(0.0, min(95.0, min_ratio - 1.5))

    fig.update_layout(
        title=dict(
            text=f"开盘集合竞价月度核准趋势（{months[0]} – {months[-1]} · 共 {len(months)} 个月）",
            font=dict(size=14, color=TEXT_COLOR, family=FONT_FAMILY),
            x=0,
            xanchor="left",
        ),
        barmode="stack",
        hovermode="x unified",
        xaxis=dict(
            showgrid=False,
            tickfont=dict(size=11, color=TEXT_COLOR, family=FONT_FAMILY),
            rangeslider=dict(visible=True, thickness=0.08),
        ),
        yaxis=dict(
            title="月度证券日数（行）",
            showgrid=True,
            gridcolor=GRID_COLOR,
            tickfont=dict(size=11, color=TEXT_COLOR, family=FONT_FAMILY),
        ),
        yaxis2=dict(
            title="核准率 (%)",
            overlaying="y",
            side="right",
            range=[y2_floor, 100.3],
            showgrid=False,
            tickfont=dict(size=11, color="#1d4ed8", family=FONT_FAMILY),
        ),
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.02,
            xanchor="right",
            x=1.0,
            font=dict(size=11, color=TEXT_COLOR, family=FONT_FAMILY),
        ),
        height=390,
        margin=dict(l=16, r=18, t=68, b=24),
        paper_bgcolor=THEME_BG,
        plot_bgcolor=THEME_BG,
        font=dict(family=FONT_FAMILY, color=TEXT_COLOR),
    )
    return fig
