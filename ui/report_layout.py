"""Shared typography, navigation, cards and source states for the research workbench."""

from html import escape
from pathlib import Path

import streamlit as st
from ui.stock_notes import stock_html

ASSETS = Path(__file__).resolve().parent / 'assets'
PAGES = ('数据质量', '因子库', '研究实验')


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
