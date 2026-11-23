"""公式版本、训练候选和复用预测在实验室中保持一致。"""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import duckdb
import pandas as pd

from quant_core.lab_data import join
from quant_core.lab_market_formulas import monthly_values, published_jobs
from quant_core.lab_spec import defaults, verify
from quant_core.lab_store import LabStore, source_pins


class MarketFormulaInputsTest(unittest.TestCase):
    def test_registered_model_and_replayed_model_bind_only_their_formulas(self):
        p = defaults() | dict(mode='train', factors=['mom_20', 'overnight_trend_120'])
        verify(p)
        pins = source_pins(p['factors'])
        self.assertEqual(set(pins['market_formulas']['factors']), {'overnight_trend_120'})
        self.assertNotIn('market_formulas', source_pins(['mom_20']))
        store = SimpleNamespace(get=Mock(return_value={'pins': pins}))
        replay = defaults() | dict(source='local/' + '1'*32 + '/0')
        self.assertEqual(LabStore.input_pins(store, replay), pins)

    def test_incomplete_release_and_other_frozen_historical_inputs_are_rejected(self):
        market = dict(kind='market_factor_history_v1', sources={'frozen':'accepted'}, months={'2021-01':{}})
        definition = dict(expression='x', name='n', lookback=1)
        job = dict(state='running', market_ref='market', definition={'sha256':'def'}, months={})
        reader = Mock()
        reader.json.side_effect = lambda ref: definition if isinstance(ref, dict) else {'market':market,'job':job}[ref]
        pins = dict(market='market', factors={'f':dict(job='job', definition_sha256='def', name='n', expression='x')})
        for source in ('different', 'accepted'):
            with self.assertRaises(ValueError):
                published_jobs(reader, pins, source)

    def test_monthly_values_keep_nulls_and_require_same_core_and_lookback(self):
        p = '2021-01'
        source = dict(open_selection='open', base_core='core')
        month = dict(source=source, calendar=['2021-01-04'], data='bar')
        market = dict(months={p:month})
        mart = dict(versions=[dict(period=p, selection='open')])
        part = dict(period=p, definition='def', inputs=[dict(period=p, calendar=month['calendar'], data='bar')], data='data')
        job = dict(months={p:'month'}, definition='def')
        reader = Mock()
        reader.json.side_effect = {'open':dict(base_core='core'), 'month':part}.__getitem__
        df = pd.DataFrame(dict(stock_code=['B','A'], security_id=['b','a'],
                               trade_date=[pd.Timestamp('2021-01-04')]*2, entry_candidate=[True,True], value=[None,0.2]))
        with duckdb.connect() as db:
            con = Mock()
            con.read_parquet.return_value = db.from_df(df)
            extra = monthly_values(reader,con,market,job,0,p,mart,'test_factor')
            ordered = join(df.iloc[::-1].drop(columns='value'), extra)
            self.assertEqual(ordered.stock_code.tolist(), ['A','B'])
            self.assertEqual(ordered.test_factor.iloc[0], 0.2)
            self.assertTrue(pd.isna(ordered.test_factor.iloc[1]))
            with self.assertRaises(ValueError):
                monthly_values(reader,con,market,job,0,p,{'versions':[]},'test_factor')
            with patch.dict(part,inputs=[]), self.assertRaises(ValueError):
                monthly_values(reader,con,market,job,0,p,mart,'test_factor')
