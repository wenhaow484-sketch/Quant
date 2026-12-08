"""An old quote and an equally old ranking must not enable today's holdings form."""
from contextlib import ExitStack
from datetime import datetime
from importlib.util import find_spec
from unittest import TestCase, skipUnless
from unittest.mock import patch

from quant_core.universe_rules import CHINA_TZ


@skipUnless(find_spec('streamlit'), 'requires the workbench dependencies')
class ClosingFreshnessUITests(TestCase):
    def test_card_and_holdings_form_follow_the_same_verified_day(self):
        from streamlit.testing.v1 import AppTest
        from ui import closing_selection as detail, today_workspace as home
        from quant_core import closing_freshness as freshness

        old, today = '2026-11-24', '2026-12-02'
        close = {'as_of': old, 'days': {}}
        archive = {'as_of': old, 'days': {old: {'signal': {'sha256': 'a' * 64}}}}
        signal = dict(signal_date=old, sealed_at=old+'T21:00:00+08:00', timing='before_open',
                      next_session=None, sources={'window':[old], 'partitions':{}}, top=[], ranked=1, rows=1)
        cal = {'tracking_from': old, 'through': today, 'dates': [old, '2026-12-01', today]}
        with ExitStack() as stubs:
            for module, name, value in (
                (home, 'latest_closing_quotes', close), (detail, 'latest_quotes', close),
                (home, 'latest_closing_picks', archive), (detail, 'latest', archive),
                (home, 'read_closing_pick_day', (signal,None)), (detail, 'read_day', (signal,None)),
                (detail, 'holding_report', (None,[])), (detail, 'LabStore', None),
                (freshness.closing_update, 'plan', cal),
            ):
                stubs.enter_context(patch.object(module,name,return_value=value))
            clock = stubs.enter_context(patch.object(freshness, 'datetime'))
            clock.now.return_value = datetime(2026,12,2,21,tzinfo=CHINA_TZ)
            app = AppTest.from_string("""
import streamlit as st
from types import SimpleNamespace
from ui.today_workspace import strategy_card_metrics
from ui.closing_selection import closing_picks
metrics = dict(strategy_card_metrics(None, SimpleNamespace(view_kind='closing_picks')))
st.text(metrics['盘后榜单状态'])
closing_picks(None)
""").run(timeout=25)
            app.radio(key='closing_picks_panel').set_value('我的持仓').run(timeout=25)
            self.assertFalse(app.exception)
            self.assertEqual(app.text[0].value, '榜单已过期')
            self.assertTrue(app.error)
            self.assertFalse(any(b.label=='保存持仓' for b in app.button))

            cal.update(dates=[old], through=old)
            app.run(timeout=25)
            self.assertEqual(app.text[0].value, '日历待核')
            self.assertTrue(app.warning)
            self.assertFalse(any(b.label=='保存持仓' for b in app.button))

            close['as_of'] = archive['as_of'] = signal['signal_date'] = today
            archive['days'] = {today: archive['days'][old]}
            cal.update(dates=[old,today], through=today)
            app.run(timeout=25)
            self.assertFalse(app.exception)
            self.assertEqual(app.text[0].value, '已更新')
            self.assertTrue(any(b.label=='保存持仓' for b in app.button))
