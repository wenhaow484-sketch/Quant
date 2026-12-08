"""Local Quant workbench with explicit research job submission."""

from functools import lru_cache
import os
from pathlib import Path
import sys

import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / 'src'):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

# Streamlit watches imported sources in PYTHONPATH as well as the entry script's folder.
# The isolated desktop interpreter adds src to sys.path above; register it for reloads too.
_watch_src = str(ROOT / 'src')
_watch_paths = [p for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p]
if _watch_src not in _watch_paths:
    os.environ['PYTHONPATH'] = os.pathsep.join([_watch_src, *_watch_paths])

from quant_core.config import load_settings
from quant_core.lab_store import LabStore
from ui.report_layout import ASSETS, PAGE_KEYS, PAGES, component, normalize_page
from ui.report_sources import SOURCE_ERRORS, source_issue
from ui.view_state import activate_page, saved
from ui.stock_notes import use_names


@lru_cache(maxsize=4)
def _read_report_css(mtime_ns: int) -> str:
    return '<style>' + (ASSETS / 'report.css').read_text(encoding='utf-8') + '</style>'


def _report_css() -> str:
    """按文件修改时间缓存样式，热重载修改 report.css 时即时生效。"""
    return _read_report_css((ASSETS / 'report.css').stat().st_mtime_ns)


def _render_page(page, settings):
    """按需懒加载当前激活工作区，避免冷启动时预加载全部重型模块（如 plotly / 研究目录）。"""
    if page == '今日决策':
        from ui.today_workspace import today_page
        today_page(settings)
    elif page == '因子研究':
        from ui.report_quality import library_page
        library_page(settings)
    elif page == '实验与回测':
        from ui.research_lab import lab_page
        lab_page(settings)
    else:
        from ui.warehouse_health import data_assets_overview
        data_assets_overview(settings)


def main():
    st.set_page_config(page_title='Quant 研究工作台', layout='wide', initial_sidebar_state='collapsed')
    st.html(_report_css())
    settings = load_settings()
    use_names(settings)
    store = LabStore(settings)
    previous_editor = st.session_state.pop('_editor_visible', None)
    if previous_editor:
        from ui.research_lab import stash_editor
        stash_editor(store, previous_editor)
    route = st.session_state.pop('lab_route', None)
    via_button = route is not None
    if 'workbench_page' not in st.session_state:
        raw_previous = saved(store, 'navigation').get('page', PAGES[0])
        previous = normalize_page(raw_previous)
        raw_page = st.query_params.get('page', previous)
        view = st.query_params.get('view')
        page = normalize_page(raw_page, view=view)
        if raw_page in ('因子库', '因子研究') and view == 'admission':
            st.session_state['_factor_view'] = '单因子准入'
        if raw_page in ('因子库', '今日决策') and view == 'closing-picks':
            st.session_state['today_selected_strategy'] = 'low_amount_closing_v1'
        elif raw_page == '今日决策' and st.query_params.get('strategy'):
            st.session_state['today_selected_strategy'] = st.query_params.get('strategy')
        if raw_page in ('研究实验', '实验与回测') and view == 'capacity':
            st.session_state['_lab_mode'] = '容量感知与中性化组合'
            st.session_state['_clear_lab_active'] = True
            st.session_state.pop('lab_detail', None)
        if raw_page in ('研究实验', '实验与回测') and view in ('model', 'account'):
            page = {'model': '模型研究', 'account': '历史回测'}[view]
        route = (page, st.query_params.get('result') or st.query_params.get('experiment'))
        st.session_state.workbench_page = previous if previous in PAGES else PAGES[0]
    if route and route[0] in ('模型研究', '历史回测'):
        st.session_state['lab_detail'] = route
        if route[1]:
            params = {'page': '实验与回测', 'view': 'model' if route[0] == '模型研究' else 'account', 'result': route[1]}
            if route[0] == '模型研究' and st.query_params.get('panel') == 'accounts':
                params['panel'] = 'accounts'
                st.session_state['open_accounts_panel'] = True
            st.query_params.from_dict(params)
        route = ('实验与回测', None)
    if route and route[0] in PAGES:
        st.session_state.workbench_page = route[0]
        if via_button or 'page' not in saved(store, 'navigation'):
            activate_page(store, route[0])
        if route[1]:
            st.session_state.pop('lab_detail', None)
            st.session_state['_open_result'] = route[1]

    def navigate():
        activate_page(store)
        st.session_state.pop('_open_result', None)
        if st.session_state.workbench_page == '今日决策':
            st.session_state.pop('today_selected_strategy', None)
        detail = st.session_state.get('lab_detail') if st.session_state.workbench_page == '实验与回测' else None
        params = {'view': 'model' if detail[0] == '模型研究' else 'account', 'result': detail[1]} if detail and detail[1] else {}
        st.query_params.from_dict({'page': st.session_state.workbench_page, **params})

    with st.container(key='desk_toolbar'):
        brand, navigation = st.columns([1, 2.0], gap='small', vertical_alignment='center')
        brand.html('<div class="mast"><i aria-hidden="true"><b></b><b></b><b></b></i>'
                   '<span>Quant 研究工作台</span><small>沪深 A 股</small></div>')
        page = navigation.radio(
            '工作台导航', PAGES, horizontal=True, label_visibility='collapsed',
            key='workbench_page', on_change=navigate, width='stretch',
        )
    try:
        with st.container(key=PAGE_KEYS[page]):
            _render_page(page, settings)
    except SOURCE_ERRORS as exc:
        st.error('此页档案待核 · ' + source_issue(exc))
    location = [page]
    if page == '实验与回测':
        location.extend(st.query_params.get(k, '') for k in ('study', 'view', 'result', 'experiment'))
    component('page_position')(key='quant_location', data={'location': '/'.join(location)})


if __name__ == '__main__':
    main()
