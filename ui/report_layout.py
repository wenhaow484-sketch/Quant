"""Shared typography, navigation, cards and source states for the research workbench."""

from html import escape
from pathlib import Path

import streamlit as st
from ui.stock_notes import stock_html

ASSETS = Path(__file__).resolve().parent / 'assets'
PAGES = ('今日决策', '因子研究', '实验与回测', '数据与运维')
PAGE_KEYS = {
    '今日决策': 'page_today',
    '因子研究': 'page_factors',
    '实验与回测': 'page_experiments',
    '数据与运维': 'page_data',
}
PAGE_ALIASES = {
    '数据质量': '数据与运维',
    '因子库': '因子研究',
    '研究实验': '实验与回测',
}


def normalize_page(page, view=None):
    """将旧版三页路由名称或参数向后兼容映射到新版四工作区名称。"""
    if page == '因子库' and view == 'closing-picks':
        return '今日决策'
    if page in PAGES:
        return page
    if page in PAGE_ALIASES:
        return PAGE_ALIASES[page]
    return PAGES[0]


def esc(value):
    return escape(str(value), quote=True)


def pct(value, digits=2):
    return '—' if value is None or value != value else f'{value:.{digits}%}'


def count(value):
    return '—' if value is None else f'{value:,}'


def heading(name, description, period=''):
    stamp = f'<span class="period">{esc(period)}</span>' if period else ''
    detail = f'<p>{esc(description)}</p>' if description else ''
    st.html(
        f'<header class="report-header"><div><h1>{esc(name)}</h1>{detail}</div>'
        f'{stamp}</header>'
    )


def statistics(items):
    cells = ''.join(
        f'<div><span>{esc(label)}</span><strong>{esc(value)}</strong></div>' for label, value in items
    )
    st.html('<div class="report-stats">' + cells + '</div>')


def section(title, caption=''):
    st.html(f'<div class="section-line"><h2>{esc(title)}</h2><span>{esc(caption)}</span></div>')


def facts(items):
    """Short labelled values, with the same reading order on narrow screens."""
    cells = ''.join(f'<div><dt>{esc(label)}</dt><dd>{esc(value)}</dd></div>' for label, value in items)
    st.html('<dl class="study-facts">' + cells + '</dl>')


def grid_table(rows, columns):
    if not rows:
        st.caption('该版本没有可显示的记录。')
        return
    head = ''.join(f'<th scope="col">{esc(label)}</th>' for _, label in columns)
    body = ''.join(
        '<tr>' + ''.join(f'<td>{stock_html(r.get(k,"—"))}</td>' for k, _ in columns) + '</tr>' for r in rows
    )
    st.html(
        '<div class="report-table-wrap"><table class="report-table"><thead><tr>'
        + head
        + '</tr></thead><tbody>'
        + body
        + '</tbody></table></div>'
    )


def component(name):
    return st.components.v2.component(
        'quant_' + name,
        html='<div class="mount"></div>',
        css=(ASSETS / 'visuals.css').read_text(encoding='utf-8'),
        js=(ASSETS / (name + '.js')).read_text(encoding='utf-8'),
    )
