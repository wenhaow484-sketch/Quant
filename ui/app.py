"""Local Quant workbench with explicit research job submission."""

from pathlib import Path
import sys

import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / 'src'):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from quant_core.config import load_settings
from quant_core.lab_store import LabStore
from ui.report_layout import ASSETS, PAGES
from ui.report_quality import quality_page, library_page
from ui.report_models import model_page
from ui.report_backtest import backtest_page
from ui.research_lab import lab_page, stash_editor
from ui.report_sources import SOURCE_ERRORS, source_issue
from ui.view_state import activate_page, saved


def main():
    st.set_page_config(page_title='Quant 研究工作台', layout='wide', initial_sidebar_state='collapsed')
    st.html('<style>' + (ASSETS / 'report.css').read_text(encoding='utf-8') + '</style>')
    st.html(
        '<div class="mast"><i aria-hidden="true"><b></b><b></b><b></b></i>Quant 研究工作台'
        '<small>沪深 A 股研究</small></div>'
    )
    settings = load_settings()
    store = LabStore(settings)
    previous_editor = st.session_state.pop('_editor_visible', None)
    if previous_editor:
        stash_editor(store, previous_editor)
    route = st.session_state.pop('lab_route', None)
    via_button = route is not None
    if 'workbench_page' not in st.session_state:
        page = st.query_params.get('page')
        route = (page, st.query_params.get('experiment' if page == '研究实验' else 'result'))
        st.session_state.workbench_page = saved(store, 'navigation').get('page', PAGES[0])
    if route and route[0] in PAGES:
        st.session_state.workbench_page = route[0]
        if via_button or 'page' not in saved(store,'navigation'):
            activate_page(store,route[0])
        if route[1]:
            st.session_state['_open_result'] = route[1]
    def navigate():
        activate_page(store)
        st.session_state.pop('_open_result', None)
        st.query_params.from_dict({'page': st.session_state.workbench_page})
    page = st.radio(
        '工作台导航',
        PAGES,
        horizontal=True,
        label_visibility='collapsed',
        key='workbench_page',
        on_change=navigate,
        width='stretch',
    )
    views = dict(zip(PAGES, (quality_page, library_page, model_page, lab_page, backtest_page)))
    try:
        with st.container(key='page_' + str(PAGES.index(page))):
            views[page](settings)
    except SOURCE_ERRORS as exc:
        st.error('此页档案待核 · ' + source_issue(exc))


if __name__ == '__main__':
    main()
