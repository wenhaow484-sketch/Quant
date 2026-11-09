"""Quant Research Workbench V0.1.1 entry point."""
import logging
from pathlib import Path
import sqlite3
import sys

import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / "src"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from quant_core.config import load_settings
from ui.backtest_page import lab
from ui.components import PAGES, WORKFLOW_PAGES, apply_style, context, field, range_input, save_context, source_caption
from ui.presentation import MODES, STRATEGIES
from ui.data import Catalog, Reader, Ref, Research, SourceError
from ui.model_page import model_page
from ui.quality_page import overview, quality
from ui.stock_page import stock_page
from ui.workspace import Workspace
from ui.workspace_page import workspace_page


def pick_version(name, label, choices, *, clear=()):
    by_digest = {ref.sha256: ref for ref in choices}
    if context().get(name) not in (None, "", *by_digest):
        st.sidebar.warning(f"已保存的{label}在当前来源中不可用，请重新选择。")
        if st.sidebar.button(f"重选{label}", key=f"reset_{name}"):
            for key in (name, *clear):
                context().pop(key, None)
            st.rerun()
        st.stop()
    selected = field(
        name, st.selectbox, label, next(iter(by_digest), ""),
        options=list(by_digest) or [""], clear=clear,
        format_func=lambda value: f"{Path(by_digest[value].path).parent.name} · {value[:12]}"
        if value else "无兼容发布版本")
    return by_digest.get(selected)


def run():
    st.set_page_config(page_title="Quant Research Workbench", layout="wide")
    apply_style()
    st.title("Quant 研究工作台")
    st.sidebar.caption("Quant Research Workbench · V0.1.1")
    page = field("page", st.sidebar.radio, "研究页面", PAGES[0], options=list(WORKFLOW_PAGES + PAGES))
    field("mode", st.sidebar.radio, "阅读模式", "simple", options=list(MODES), format_func=MODES.get,
          help="两种模式共用数据与计算结果。专业模式展开统计详情并展示表格全部字段。")
    dates_container = st.sidebar.container()
    settings = load_settings()
    if page == WORKFLOW_PAGES[4]:
        from ui.style_page import style_page
        style_page(settings)
        return
    if page == WORKFLOW_PAGES[3]:
        from ui.csmar_age_page import age_page
        age_page(settings)
        return
    workspace = Workspace(ROOT, settings.data_root)
    if page in WORKFLOW_PAGES:
        from ui.workflow_page import workflow_page
        workflow_page(settings, ROOT, page, workspace)
        return
    catalog = Catalog(Reader(settings.warehouse))
    if not catalog.models:
        if page == PAGES[5]:
            workspace_page(None, workspace, None, None)
            return
        st.warning("未找到已发布的 XGBoost 实验。请检查 Quant 本地数据根及已有发布清单。")
        st.info("研究任务、因子登记、新版实验及个人研究记录仍可从侧栏进入。")
        return
    histories = list(dict.fromkeys(Ref.parse(item["acceptance"]) for item in catalog.models.values()))
    with st.sidebar.expander("高级设置 · 数据与实验版本"):
        history = pick_version("data_version", "数据版本", histories,
                               clear=("model_version", "review_version", "audit_version", "attribution_version",
                                      "screen_version", "dates"))
        model = pick_version("model_version", "模型版本", catalog.compatible(catalog.models, "acceptance", history),
                             clear=("review_version", "attribution_version"))
        review = pick_version("review_version", "回测实验", catalog.compatible(catalog.reviews, "source", model),
                              clear=("attribution_version",))
        audit = pick_version("audit_version", "身份审计", catalog.compatible(catalog.audits, "acceptance", history),
                             clear=("screen_version",))
        attribution = pick_version("attribution_version", "归因版本",
                                   catalog.compatible(catalog.attributions, "review", review))
        screens = catalog.compatible(catalog.screens, "audit", audit)
        screen = pick_version("screen_version", "交易所名录核对", screens) if screens or context().get("screen_version") else None
    research = Research(catalog, model, review, audit, attribution, screen)
    with dates_container:
        start, end = range_input(research, widget=st.date_input)
    context_line = st.empty()
    st.caption("候选研究数据 · 尚未获得正式研究准入（research_ready=false）。市场全集、历史信息可得性和真实成交仍有限制。")
    update_view = False
    restored = st.session_state.get("restored_view")
    if page != PAGES[5]:
        with st.sidebar.expander("保存与恢复研究视图"):
            st.caption("保存本页、日期、版本与筛选条件。恢复入口位于研究记录页的「常用视图」。")
            with st.form("save_view"):
                name = st.text_input("视图名称", max_chars=100, placeholder="例如 3月调仓亏损研究")
                save = st.form_submit_button("保存当前视图")
                if restored:
                    update_view = st.form_submit_button(f"更新已恢复的视图「{restored['name']}」")
    else:
        save = False
    pages = {
        PAGES[0]: lambda: overview(research, catalog, workspace),
        PAGES[1]: lambda: quality(research, start, end),
        PAGES[2]: lambda: model_page(research, start, end),
        PAGES[3]: lambda: lab(research, start, end),
        PAGES[4]: lambda: stock_page(research, start, end),
        PAGES[5]: lambda: workspace_page(research, workspace, start, end),
    }
    pages[page]()
    context_line.caption(f"展示区间 {start} 至 {end} · {STRATEGIES.get(context().get('strategy'), 'XGBoost 基线研究')} · "
                         f"{MODES[context()['mode']]}")
    source_caption(research)
    if save or update_view:
        workspace.save("view", name or (restored["name"] if update_view else ""), save_context(),
                       restored["id"] if update_view else None)
        st.sidebar.success("已保存本地视图。")


def main():
    logging.getLogger("quant.workbench").setLevel(logging.INFO)
    if not logging.getLogger("quant.workbench").handlers:
        logging.getLogger("quant.workbench").addHandler(logging.StreamHandler())
    try:
        run()
    except (SourceError, ValueError) as error:
        st.error(str(error))
    except FileNotFoundError as error:
        st.error('所选冻结来源缺少必要文件：'+(Path(error.filename).name if error.filename else '请核对发布清单'))
    except (OSError, sqlite3.Error, KeyError, TypeError):
        st.error("工作区不可读，或发布清单缺少所需字段。请核对本地配置、来源及版本。")


if __name__ == "__main__":
    main()
