"""Display formatting at the workbench boundary. Widget values and export columns stay raw."""
from contextvars import ContextVar
from html import escape
import pandas as pd

from quant_core.config import load_settings
from quant_core.stock_names import CODE, annotate, names_for_display


_notes = ContextVar('workbench_stock_notes',default=None)
CODE_COLUMNS = {'stock_code','code','stock','symbol','security','security_id','sid','股票','证券','证券代码',
                '代码','股票代码','交易代码','登记持仓','证券身份','稳定身份'}


def use_names(settings):
    _notes.set(names_for_display(settings))


def stock_text(value):
    if not isinstance(value,str) or not CODE.fullmatch(value):
        return value
    notes = _notes.get()
    if notes is None:
        notes = names_for_display(load_settings())
        _notes.set(notes)
    return annotate(value,notes)


def stock_html(value, *, stacked=False):
    label = stock_text(value)
    if not isinstance(value,str) or label == value:
        return escape(str(value))
    note = label[len(value):]
    if stacked:
        note = note.removeprefix("（").removesuffix("）")
    return (f'<span class="stock-code">{escape(value)}</span>'
            f'<span class="stock-note">{escape(note)}</span>')


def stock_frame(frame):
    if not isinstance(frame,pd.DataFrame):
        return frame
    cols = [col for col in frame if col in CODE_COLUMNS]
    # Streamlit transports the original Arrow data and a separate display-values
    # table for Styler. Search inputs, row-click indices and CSVs keep raw values.
    if cols:
        styled = frame.style.format({col:stock_text for col in cols})
        if any(isinstance(x,str) and CODE.fullmatch(x) for x in frame.index):
            styled.format_index(stock_text,axis=0)
        return styled
    return frame
