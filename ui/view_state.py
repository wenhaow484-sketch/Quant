"""Durable, parent-scoped controls for the single-user workbench."""
import sqlite3
import hashlib
import json

import streamlit as st


def saved(store, scope):
    cache = st.session_state.setdefault('_workbench_views', {})
    if scope not in cache:
        try:
            cache[scope] = store.view(scope)
        except (sqlite3.Error,json.JSONDecodeError):
            st.session_state["_preference_unavailable"]=True
            cache[scope] = {}
    return cache[scope]


def _persist(store,scope,values):
    if not st.session_state.get("_preference_unavailable"):
        try:
            store.save_view(scope,values)
        except sqlite3.Error:
            st.session_state["_preference_unavailable"]=True


def remember(store, scope, **fields):
    current = saved(store, scope)
    changes = {k: v for k, v in fields.items() if k not in current or current[k] != v}
    if changes:
        _persist(store,scope,changes)
        current.update(changes)


def widget_key(scope, field):
    return 'view_' + hashlib.sha256(f'{scope}/{field}'.encode()).hexdigest()[:20]


def named_widget_key(scope, field, labels):
    # Streamlit keeps the selected text client-side. Remount when displayed choices change.
    return widget_key(scope, field + '/' + json.dumps(list(labels), ensure_ascii=False))


def activate_page(store, page=None):
    page = page or st.session_state.get('workbench_page')
    if page:
        # A second tab may have become active since this session read its cache.
        _persist(store,'navigation',{'page':page})
        saved(store,'navigation')['page']=page


def user_change(store, scope, **fields):
    remember(store, scope, **fields)
    activate_page(store)


def select(store, scope, field, label, options, *, default=None, force=None, labeler=str,
           host=st, kind='selectbox', mutable_labels=False, on_select=None, **kwargs):
    options = list(options)
    key = named_widget_key(scope, field, map(labeler, options)) if mutable_labels else widget_key(scope, field)
    current = st.session_state.get(key, saved(store, scope).get(field, default))
    if force in options:
        current = force
    if current not in options:
        current = default if default in options else options[0]
    if force in options or st.session_state.get(key) != current:
        st.session_state[key] = current
    def change():
        value = st.session_state[key]
        user_change(store, scope, **{field: value})
        if on_select is not None:
            on_select(value)
    if kind == 'radio':
        chosen = host.radio(label, options, horizontal=True, format_func=labeler, key=key,
                            on_change=change, **kwargs)
    else:
        chosen = host.selectbox(label, options, format_func=labeler, key=key, on_change=change, **kwargs)
    # Keep the first displayed choice stable if newer studies or runs arrive.
    remember(store, scope, **{field: chosen})
    return chosen


def text_field(store, scope, field, label, **kwargs):
    key = widget_key(scope, field)
    if key not in st.session_state:
        st.session_state[key] = saved(store, scope).get(field, '')
    return st.text_input(label, key=key, on_change=lambda: user_change(store, scope, **{field: st.session_state[key]}), **kwargs)


def disclosure(store, scope, field, label, default=False):
    key = widget_key(scope, field)
    return st.expander(label, expanded=bool(saved(store, scope).get(field, default)), key=key,
                       on_change=lambda: user_change(store, scope, **{field: st.session_state[key]}))
