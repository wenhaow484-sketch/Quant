"""从数据总览打开指定域的既有明细。"""

import streamlit as st

from quant_core.workbench.reports import SOURCE_ERRORS, source_issue


def render_domain_detail(settings, domain, day=None):
    """day 来自月历时，将当日口径传到明细。旧直达入口沿用原有查询参数。"""
    if domain == "daily":
        from ui.closing_quality import closing_quality
        closing_quality(settings, selected_day=day)
    elif domain == "opening_auction":
        from ui.auction_quality import auction_quality_view
        auction_quality_view(settings, selected_day=day)
    elif domain == "minute_bars":
        from ui.minute_quality import minute_quality
        minute_quality(settings, selected_day=day)
    elif domain == "lhb":
        from ui.lhb_quality import lhb_quality
        lhb_quality(settings, selected_day=day)
    elif domain == "finance":
        from quant_core.infra.publication import PublicationReader
        from ui.early_financial_inputs import show_early_financial_inputs
        from ui.report_quality import finance_quality

        finance_quality(settings)
        try:
            show_early_financial_inputs(PublicationReader(settings), "quality")
        except SOURCE_ERRORS as exc:
            st.warning("早期财务来源待核 · " + source_issue(exc))
    else:
        raise ValueError("未知的数据明细类型")
