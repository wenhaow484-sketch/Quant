import unittest

import pandas as pd

from quant_core.identity_exchange_screen import compare_spans


class IdentityExchangeScreenTests(unittest.TestCase):
    def test_unknown_and_competing_dates_remain_visible(self):
        spans = pd.DataFrame({
            'stock_code':['000001.SZ','000002.SZ'],
            'first_seen':pd.to_datetime(['2025-01-01','2025-01-05']),
            'last_seen':pd.to_datetime(['2025-02-20','2025-02-20']),
        })
        events = pd.DataFrame([
            ('000001.SZ','listed','2025-01-02'), ('000001.SZ','listed','2024-12-01'),
            ('000002.SZ','delisted','2025-02-20'), ('000003.SZ','delisted','2025-02-20'),
        ], columns=['stock_code','kind','date'])
        result = compare_spans(spans, events)
        self.assertEqual(int(result.competing_dates.sum()), 2)
        self.assertEqual(int(result.before_listed.sum()), 1)
        self.assertEqual(int(result.on_or_after_delisted.sum()), 1)
        self.assertEqual(int(result.first_seen.isna().sum()), 1)
