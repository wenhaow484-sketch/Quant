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
from ui.report_layout import ASSETS, PAGES, component
from ui.report_quality import quality_page, library_page
from ui.research_lab import lab_page, stash_editor
from ui.report_sources import SOURCE_ERRORS, source_issue
from ui.view_state import activate_page, saved
from ui.stock_notes import use_names


def main():
    st.set_page_config(page_title='Quant 研究工作台', layout='wide', initial_sidebar_state='collapsed')
    st.html('<style>' + (ASSETS / 'report.css').read_text(encoding='utf-8') + '</style>')
    settings = load_settings()
    use_names(settings)
    store = LabStore(settings)
    previous_editor = st.session_state.pop('_editor_visible', None)
    if previous_editor:
        stash_editor(store, previous_editor)
    route = st.session_state.pop('lab_route', None)
    via_button = route is not None
    if 'workbench_page' not in st.session_state:
        previous = saved(store,'navigation').get('page',PAGES[0])
        page = st.query_params.get('page',previous)
        view = st.query_params.get('view')
        if page=='因子库' and view in ('admission', 'closing-picks'):
            st.session_state['_factor_view']={'admission':'单因子准入','closing-picks':'盘后选股'}[view]
        if page=='研究实验' and view in ('model','account'):
            page = {'model':'模型研究','account':'历史回测'}[view]
        route = (page,st.query_params.get('result') or st.query_params.get('experiment'))
        st.session_state.workbench_page = previous if previous in PAGES else '研究实验'
    if route and route[0] in ('模型研究','历史回测'):
        st.session_state['lab_detail'] = route
        if route[1]:
            params={'page':'研究实验','view':'model' if route[0]=='模型研究' else 'account','result':route[1]}
            if route[0]=='模型研究' and st.query_params.get('panel')=='accounts':
                params['panel']='accounts'
                st.session_state['open_accounts_panel']=True
            st.query_params.from_dict(params)
        route = ('研究实验',None)
    if route and route[0] in PAGES:
        st.session_state.workbench_page = route[0]
        if via_button or 'page' not in saved(store,'navigation'):
            activate_page(store,route[0])
        if route[1]:
            st.session_state.pop('lab_detail',None)
            st.session_state['_open_result'] = route[1]
    def navigate():
        activate_page(store)
        st.session_state.pop('_open_result', None)
        detail = st.session_state.get('lab_detail') if st.session_state.workbench_page=='研究实验' else None
        params = {'view':'model' if detail[0]=='模型研究' else 'account','result':detail[1]} if detail and detail[1] else {}
        st.query_params.from_dict({'page': st.session_state.workbench_page,**params})
    with st.container(key='desk_toolbar'):
        brand, navigation = st.columns([1, 1.7], gap='small', vertical_alignment='center')
        brand.html('<div class="mast"><i aria-hidden="true"><b></b><b></b><b></b></i>'
                   '<span>Quant 研究工作台</span><small>沪深 A 股</small></div>')
        page = navigation.radio(
            '工作台导航', PAGES, horizontal=True, label_visibility='collapsed',
            key='workbench_page', on_change=navigate, width='stretch',
        )
    views = {'数据质量':quality_page,'因子库':library_page,'研究实验':lab_page}
    try:
        with st.container(key='page_' + str(PAGES.index(page))):
            views[page](settings)
    except SOURCE_ERRORS as exc:
        st.error('此页档案待核 · ' + source_issue(exc))
    location = [page]
    if page == '研究实验':
        location.extend(st.query_params.get(k,'') for k in ('study','view','result','experiment'))
    component('page_position')(key='quant_location', data={'location':'/'.join(location)})


if __name__ == '__main__':
    main()
