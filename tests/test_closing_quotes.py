import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from quant_core.closing_quotes import _combine_price_batches, collect_quotes_range
from quant_core.config import Settings
from quant_core.lake import Lake


class FakeQuotes:
    def __init__(self, settings):
        self._approved = set()
        self.meta = {}
        self.sensitive_values = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def fetch(self, method, params):
        codes = ['600000.SH', '000001.SZ', '000002.SZ']
        days = ['20230103', '20230104']
        data = []
        for day in params.get('date', days):
            for code in params.get('symbol', codes):
                suspended = code == codes[2] and day == days[0]
                row = {'symbol': code, 'date': day}
                if method == 'get_trade_list' and suspended:
                    continue
                if method == 'get_st_list':
                    row['is_st'] = code == codes[2]
                if method == 'get_suspended_list':
                    row['is_suspended'] = suspended
                if method == 'get_stock_daily':
                    row.update(open=10, high=11, low=9, close=10, pre_close=10, volume=0 if suspended else 200,
                               amount=0 if suspended else (2500 if code == codes[0] else 2000),
                               limit_up=12, limit_down=8, trade_status='1' if suspended else '0')
                if method == 'get_stock_daily_post':
                    row.update(open=20, close=20)
                data.append(row)
        return pd.DataFrame(data)


class ClosingQuotesTests(unittest.TestCase):
    def test_market_pool_keeps_suspensions_and_audits_quantity_and_reuses_receipts(self):
        days = ['2023-01-03','2023-01-04']
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            wh = root / 'warehouse'
            s = Settings(root/'example.toml',root,wh,wh/'raw',wh/'core',wh/'mart',wh/'state',wh/'reports',wh/'catalog.duckdb','')
            # The earlier, partial vendor response must remain on disk but cannot satisfy today's request.
            with Lake(replace(s, catalog=s.state/'forward_receipts_v1.duckdb')) as old:
                old.save_raw('get_trade_list',dict(exchange='SH',date=['20230103','20230104']),
                             pd.DataFrame({'symbol':['600000.SH','600000.SH'],'date':['20230103','20230104']}),{})
            with patch('quant_core.closing_quotes._unit_source', return_value={'path':'units','sha256':'0'*64}):
                with patch('quant_core.closing_quotes._CloseProvider', FakeQuotes):
                    delivered = collect_quotes_range(s, days)
                with patch('quant_core.closing_quotes._CloseProvider', side_effect=AssertionError('unexpected download')):
                    replay = collect_quotes_range(s, days)
        self.assertEqual(list(delivered),days)
        for day, (panel, meta) in delivered.items():
            self.assertEqual(len(panel),3)
            self.assertEqual(len(meta['raw_receipts']),5)
            self.assertEqual(meta['raw_receipts'],replay[day][1]['raw_receipts'])
            self.assertEqual(meta['quantity_anomalies'],1)
            self.assertTrue(panel.loc[panel.stock_code.eq('600000.SH'),'amount_cny'].isna().all())
            self.assertEqual(panel['open_post'].tolist(),[20]*3)
        day1 = delivered[days[0]][0].set_index('stock_code')
        self.assertTrue(day1.loc['000002.SZ','is_suspended'])
        self.assertEqual(day1.loc['000002.SZ','volume_shares'],0)

    def test_rejects_future_and_unordered_days_before_fetch(self):
        for days in ([], ['2200-07-01'], ['2023-01-03','2023-01-03'], ['2023-01-04','2023-01-03']):
            with self.subTest(days=days):
                with self.assertRaisesRegex(ValueError,'date_range_invalid'):
                    collect_quotes_range(None,days)

    def test_separately_requested_post_adjusted_prices_must_match(self):
        method = 'get_stock_daily_post'
        requests = [(method, {'symbol':['000001.SZ','600000.SH']}), (method, {'symbol':['600000.SH']})]
        main = pd.DataFrame({'stock_code':requests[0][1]['symbol'],'trade_date':pd.Timestamp('2023-01-04'),
                             'open':[10.,12.],'close':[11.,13.]})
        repeat = main.iloc[1:].copy()
        repeat['open'] *= 2
        with patch('quant_core.closing_quotes.observations',return_value=[(method,main),(method,repeat)]):
            with self.assertRaises(AssertionError):
                _combine_price_batches(None,[],requests,['open','close'])
