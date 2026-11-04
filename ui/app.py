"""Quant Research Workbench V0.1 entry point."""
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
from ui.components import PAGES, context, field, range_input, save_context, source_caption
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
        name, st.sidebar.selectbox, label, next(iter(by_digest), ""),
        options=list(by_digest) or [""], clear=clear,
        format_func=lambda value: f"{Path(by_digest[value].path).parent.name} · {value[:12]}"
        if value else "无兼容发布版本")
    return by_digest.get(selected)


def run():
    st.set_page_config(page_title="Quant Research Workbench", layout="wide")
    st.title("Quant Research Workbench")
    st.sidebar.caption("V0.1 · 本地冻结研究")
    page = field("page", st.sidebar.radio, "研究页面", PAGES[0], options=list(PAGES))
    settings = load_settings()
    workspace = Workspace(ROOT, settings.data_root)
    catalog = Catalog(Reader(settings.warehouse))
    if not catalog.models:
        st.warning("未找到已发布的 XGBoost 实验。请检查 Quant 本地数据根及已有发布清单。")
        return
    histories = list(dict.fromkeys(Ref.parse(item["acceptance"]) for item in catalog.models.values()))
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
    start, end = range_input(research)
    st.caption(f"展示日期 {start} 至 {end} · 策略 {context().get('strategy', 'xgb')} · research_ready=false")
    source_caption(research)
    with st.expander("来源版本与完整 SHA-256"):
        st.json(research.provenance)
    update_view = False
    restored = st.session_state.get("restored_view")
    if page != PAGES[5]:
        with st.sidebar.form("save_view"):
            name = st.text_input("视图名称", max_chars=100)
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
    except (OSError, sqlite3.Error, KeyError, TypeError):
        st.error("工作区不可读，或发布清单缺少所需字段。请核对本地配置、来源及版本。")


if __name__ == "__main__":
    main()
