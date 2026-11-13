"""Local, read-only Quant research workbench."""

from pathlib import Path
import sys

import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / 'src'):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from quant_core.config import load_settings
from ui.report_layout import ASSETS, PAGES
from ui.report_quality import quality_page, library_page
from ui.report_models import model_page
from ui.report_backtest import backtest_page
from ui.report_sources import SOURCE_ERRORS, source_issue


def main():
    st.set_page_config(page_title='Quant 研究工作台', layout='wide', initial_sidebar_state='collapsed')
    st.html('<style>' + (ASSETS / 'report.css').read_text(encoding='utf-8') + '</style>')
    st.html(
        '<div class="mast"><i aria-hidden="true"><b></b><b></b><b></b></i>Quant 研究工作台'
        '<small>沪深 A 股研究</small></div>'
    )
    page = st.radio(
        '工作台导航',
        PAGES,
        horizontal=True,
        label_visibility='collapsed',
        key='workbench_page',
        width='stretch',
    )
    views = dict(zip(PAGES, (quality_page, library_page, model_page, backtest_page)))
    try:
        views[page](load_settings())
    except SOURCE_ERRORS as exc:
        st.error('此页档案待核 · ' + source_issue(exc))


if __name__ == '__main__':
    main()
