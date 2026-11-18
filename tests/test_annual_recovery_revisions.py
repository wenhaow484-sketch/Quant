import unittest

import duckdb

from quant_core.annual_recovery_revisions import apply_month


class ClosingAssetRevisions(unittest.TestCase):
    def setUp(self):
        self.c=duckdb.connect()
        self.addCleanup(self.c.close)
        self.c.execute("""CREATE TABLE corrected_assets AS SELECT 'A' sid,DATE '2022-09-30' report_period,
          DATE '2021-09-30' part,DATE '2022-11-01' pub,DATE '2023-01-01' last_day,
          70.0 old_amount,90.0 amt,'closing' route,'source' witness;
          CREATE TABLE financial_inputs AS SELECT ord,'A' security_id,'A' stock_code,DATE '2022-11-01'+ord::INT trade_date,
          true price_volume_valid,DATE '2022-09-30' report_period,DATE '2022-10-25' first_disclosure,'general_only' kind,
          70::DOUBLE assets_prior_end_cny,130::DOUBLE assets_end_cny,-11::DOUBLE consolidated_profit_ttm_cny
          FROM range(3) t(ord);
          CREATE TABLE model_features AS SELECT ord,security_id,stock_code,trade_date,price_volume_valid,
            CASE WHEN ord=2 THEN NULL ELSE -.11::DOUBLE END consolidated_roa_ttm FROM financial_inputs""")

    def test_revision_next_day_recomputes_negative_roa_and_keeps_missing(self):
        apply_month(self.c)
        self.assertEqual(self.c.execute('SELECT assets_prior_end_cny FROM revision_inputs ORDER BY ord').fetchall(),[(70,),(90,),(90,)])
        self.assertEqual(self.c.execute('SELECT consolidated_roa_ttm FROM revision_features ORDER BY ord').fetchall(),
                         [(-.11,),(-.1,),(None,)])

    def test_existing_old_formula_must_reconcile(self):
        self.c.execute('UPDATE model_features SET consolidated_roa_ttm=-.3 WHERE ord=1')
        with self.assertRaisesRegex(ValueError,'reconciled'):
            apply_month(self.c)
