from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core import closing_update as update


class ClosingUpdateTests(unittest.TestCase):
    def test_closed_clock_and_session_gaps(self):
        self.assertEqual(update.closed_through('2026-11-25 06:59:59+00:00'), date(2026,11,24))
        self.assertEqual(update.closed_through('2026-11-25 07:01:00+00:00'), date(2026,11,25))
        days = ['2026-11-24', '2026-11-25', '2026-11-26', '2026-11-27', '2026-12-01']
        self.assertEqual(list(update._session_groups(days[0:1] + days[2:], days)),
                         [('2026-11', days[:1]), ('2026-11', days[2:4]), ('2026-12', days[4:])])

    def test_versioned_daily_release_readback_and_failed_retry(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            s = SimpleNamespace(warehouse=root, data_root=root, reports=root/'reports', mart=root/'mart')
            day = '2026-11-25'
            ids = ['600001.SH','000001.SZ']
            quotes = pd.DataFrame({'stock_code': ids, 'trade_date': day, **{
                k: [10., 11.] for k in update.TRACKED if k not in ('market_cap_cny','ep','bp')}})
            finance = pd.DataFrame(dict(stock_code=ids, trade_date=day, market_cap_cny=[10.,None],
                                        ep=[-.1,None], bp=[1.,None], finance_checked=[True,True]))
            task = dict(tracking_from=day, calendars={'2026': {}}, baseline={})
            def publish(previous, data, version):
                return update._run_group(s, [day], task, {}, previous,
                    lambda *_: {day:(quotes,{})}, lambda *_: {day:(data, {'revision':version})})
            first = publish(None, finance, 1)
            row = first['summary'][0]
            self.assertEqual((row['finance_checked'],row['cap_complete'],row['ep_complete']), (2,1,1))
            self.assertEqual(update.load_day(s,day).stock_code.tolist(), sorted(ids))
            self.assertEqual(publish(first,finance,1)['release'], first['release'])
            revised = finance.assign(market_cap_cny=[10.,9.], ep=[-.1,.2])
            second = publish(first, revised, 2)
            self.assertNotEqual(second['release'],first['release'])
            self.assertEqual(update.load_day(s,day,first).ep.notna().sum(),1)
            self.assertEqual(update.load_day(s,day,second).ep.notna().sum(),2)
            with self.assertRaisesRegex(ValueError,'universe_mismatch'):
                publish(second, revised.iloc[:1], 3)
            self.assertEqual(update.latest(s)['release'], second['release'])

    def test_late_session_does_not_block_other_days(self):
        days = ['2026-11-23','2026-11-24','2026-11-25']
        task = dict(dates=days, new=days, pending=[])
        published = []
        def partly_available(settings, group, *args):
            if days[1] in group:
                raise ValueError('closing_quote_source_incomplete:test')
            published.extend(group)
            return dict(as_of=group[-1])
        with TemporaryDirectory() as t, patch.object(update, 'plan', return_value=task), \
                patch.object(update, '_run_group', side_effect=partly_available):
            settings = SimpleNamespace(reports=Path(t))
            with self.assertRaisesRegex(ValueError, 'closing_quotes_pending:2026-11-24'):
                update.run(settings)
        self.assertEqual(published, [days[0],days[2]])
