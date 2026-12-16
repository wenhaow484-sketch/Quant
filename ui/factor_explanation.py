"""Read-only explanation of the exact formula and hypothesis pinned to a factor."""
from functools import lru_cache
import json
from pathlib import Path
from urllib.parse import urlsplit

import streamlit as st

from quant_core.infra.publication import PublicationReader
from ui.report_layout import esc
from quant_core.workbench.reports import SOURCE_ERRORS, source_issue


@lru_cache(maxsize=1)
def notes():
    return json.loads(Path(__file__).with_name('factor_explanations.json').read_bytes())


def paper_link(url, title):
    if not url or urlsplit(url).scheme not in ('https','http'):
        return ''
    return f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{esc(title)}</a>'


def show_explanation(key, item):
    name, expression = item['name'], item['expression']
    note = notes().get(key,{})
    if note.get('expression') != expression:
        note = {}
    theory = note.get('theory') or item.get('rationale') or '此版本尚未登记研究假设。'
    fields = []
    if note.get('calculation'):
        fields.append(('怎么算、谁得高分',f'<p>{esc(note["calculation"])}</p>'))
    fields.append(('评分公式',f'<code>{esc(expression)}</code>'))
    if note.get('example'):
        fields.append(('举个例子',f'<p>{esc(note["example"])}</p>'))
    fields.append(('理论依据与研究假设',f'<p>{esc(theory)}</p>'))
    links = [paper_link(item.get('source'),'登记的研究参考')]
    if note.get('reference_url'):
        links.append(paper_link(note['reference_url'], note['reference_title']))
    body = ''.join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label,value in fields)
    sources = ' · '.join(link for link in links if link)
    st.html(f'<section class="factor-explanation" aria-label="因子说明"><header><h2>因子说明</h2>'
            f'<span>{esc(name)}</span></header><dl>{body}</dl>'
            + (f'<div class="factor-references">{sources}</div>' if sources else '') + '</section>')


def show_pinned_explanation(reader, ref, key, expression=None):
    try:
        item = reader.json(ref)['factors'][key]
        if expression is not None and item['expression'] != expression:
            raise ValueError('评分版本与因子登记的表达式不同')
        show_explanation(key,item)
    except SOURCE_ERRORS as exc:
        st.warning('因子说明来源待核 · '+source_issue(exc))


def show_model_explanation(catalog, model):
    prediction = model['prediction']
    reader = PublicationReader(catalog.store.settings)
    if prediction.get('kind')=='rank_exit_scoring_v1':
        show_pinned_explanation(reader,prediction['admission'],prediction['factor'],prediction['expression'])
        return
    owner = catalog.accounts.get(model['source'])
    keys = prediction.get('score_factors',prediction.get('factors',[])[:1])
    if owner and len(keys)==1:
        mining = catalog.store.get(owner['run'])['pins'].get('factor_mining')
        if mining and keys[0] in mining['factors']:
            show_pinned_explanation(reader,mining['release'],keys[0])
