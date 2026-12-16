import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.lake import json_new, parquet_new
from quant_core import market_formula_store
from quant_core.market_formula import compile_formula, evaluate_formula
from quant_core.market_formula_store import (
    formula_catalog, load_draft, preview_formula, publish_formula, save_draft, sync_formulas,
)
from quant_core.market_month import file_reference


def quotes(days):
    rows = []
    for code, price in [('A', 10.), ('B', 10.), ('C', 5.), ('D', 30.)]:
        for i, day in enumerate(days):
            rows.append(dict(stock_code=code, security_id=code, trade_date=pd.Timestamp(day),
                             close=price + i, open=price + i, close_post=price+i, open_post=price+i,
                             amount_cny=10., volume_shares=0., is_suspended=False, identity_warning=False,
                             trade_status_native='0', units_verified=True, entry_candidate=code != 'D', post_chain='first'))
    return pd.DataFrame(rows)


class FormulaTest(unittest.TestCase):
    def test_language_limits(self):
        for expr in ('1', 'close[-1]', 'close.real', 'log(x=close)', 'lag(close,-1)',
                     'lag(close,0)', 'rolling_std(close,1)', 'lag(lag(close,252),1)',
                     'lag(close,2.5)', 'rank(close_post)', 'close_post+open',
                     'log(close_post)/log(close_post)', '__import__("os")', 'volume_shares**2',
                     'sum([close])', 'close / 1e999', 'lag(close, True)'):
            with self.subTest(expr=expr), self.assertRaises(ValueError):
                compile_formula(expr)
        tree = compile_formula('rank(abs(close_post / rolling_mean(close_post, 3) - 1))')
        self.assertEqual(tree.lookback, 2)
        self.assertEqual(tree.fields, ('close_post',))

    def test_clock_rank_ties_and_continuity(self):
        days = pd.date_range('2021-01-28', periods=4)
        df = quotes(days)
        def run(expr):
            return evaluate_formula(compile_formula(expr), df, days).set_index(['stock_code','trade_date'])
        ranks = run('rank(close)')
        self.assertAlmostEqual(ranks.loc['C'].value.iloc[0], 1 / 3)
        self.assertAlmostEqual(ranks.loc['A'].value.iloc[0], 2.5 / 3)
        self.assertTrue(ranks.loc['D'].value.isna().all())
        rev = run('close_post / lag(close_post,2) - 1')
        self.assertAlmostEqual(rev.loc[('A', days[-1]),'value'], 13/11-1)
        df.loc[df.trade_date == days[-1], 'post_chain'] = 'second'
        self.assertEqual(run('close_post / lag(close_post,2)').loc[('A', days[-1]),'status'],
                         'unverified_post_bridge')
        self.assertAlmostEqual(run('rolling_std(close,3)').loc[('A',days[-1]),'value'], 1)
        df.loc[df.trade_date == days[1], 'is_suspended'] = True
        self.assertEqual(run('lag(close,2)').loc[('B',days[2]),'status'], 'invalid_window_input')
        df.drop(df.index[(df.trade_date == days[1]) & (df.stock_code == 'A')], inplace=True)
        self.assertEqual(run('rolling_min(close,3)').loc[('A',days[2]),'status'], 'insufficient_contiguous_history')

    def test_units_domains_and_prefix(self):
        days = pd.date_range('2021-01-28', periods=4)
        df = quotes(days)
        df.loc[df.stock_code == 'A', 'units_verified'] = False
        for expr, status in [('log(volume_shares)','invalid_log_domain'),
                             ('close / volume_shares','division_by_zero')]:
            output = evaluate_formula(compile_formula(expr), df, days)
            self.assertEqual(set(output.loc[output.stock_code == 'A','status']), {'units_unverified'})
            self.assertEqual(set(output.loc[output.stock_code == 'B','status']), {status})
        formula = compile_formula('rolling_max(rank(close),2)')
        full = evaluate_formula(formula,df,days)
        short = evaluate_formula(formula,df[df.trade_date < days[-1]],days[:-1])
        pd.testing.assert_frame_equal(full[full.trade_date < days[-1]].reset_index(drop=True),short)
        df.loc[df.trade_date.eq(days[0]),'trade_status_native'] = None
        flagged = evaluate_formula(compile_formula('close'), df, days)
        self.assertEqual(flagged.loc[flagged.entry_candidate,'status'].iloc[0], 'unknown_or_nontrading_state')

    def test_publication_draft_reuse_revision_and_hash_validation(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            warehouse = root/'warehouse'
            warehouse.mkdir()
            settings = SimpleNamespace(config_path=root/'conf', data_root=root, warehouse=warehouse,
                                       mart=warehouse/'mart', state=warehouse/'state')
            months = {}
            def add(period, days, label, bump=0):
                frame = quotes(days)
                frame['close'] += bump
                path = warehouse/(label+'.parquet')
                parquet_new(frame,path)
                months[period] = dict(calendar=days,data=file_reference(settings,path))
            def freeze(label):
                target=warehouse/(label+'.json')
                json_new(target,dict(kind='market_factor_history_v1',months=months))
                return file_reference(settings,target)
            def contents(ref):
                return json.loads((warehouse/ref['path']).read_text(encoding='utf-8'))
            add('2020-12',['2020-12-31'],'dec')
            add('2021-01',['2021-01-04','2021-01-05'],'jan')
            first = freeze('one')
            expression = 'close / lag(close, 1) - 1'
            result = preview_formula(settings,first,expression,'2021-01')
            self.assertEqual(int(result.value.notna().sum()),6)
            self.assertEqual(formula_catalog(settings,first),{})
            with patch('quant_core.market_formula_store._draft_file',return_value=root/'draft.json'):
                self.assertEqual(load_draft()['expression'],'')
                self.assertEqual(save_draft('示例','close / '),load_draft())
            with patch('quant_core.market_formula_store.subprocess.Popen') as launch:
                launch.return_value.pid = 1
                job = publish_formula(settings,first,'示例',expression)
                launch.assert_called_once()
                self.assertIn('--write', launch.call_args.args[0])
            key = job['key']
            initial = sync_formulas(settings,first,key=key)[key]
            self.assertEqual(initial['state'],'complete')
            part = contents(initial['months']['2021-01'])
            self.assertEqual(part['execution']['engine'], contents(initial["definition"])["engine"])
            self.assertEqual(part['execution']['calculation_sha256'], market_formula_store._LOADED_SOURCES[1])
            with patch.object(market_formula_store, "sha256", return_value="f"*64):
                with self.assertRaisesRegex(ValueError, "重新启动"):
                    market_formula_store._engine()
            self.assertEqual(part['statistics']['candidates'],6)
            self.assertEqual(part['statistics']['daily'][0]['valid'],3)
            add('2021-02',['2021-02-01'],'feb')
            second = freeze('two')
            with patch.object(market_formula_store,'_calculate',wraps=market_formula_store._calculate) as calculate:
                expanded = sync_formulas(settings,second)[key]
                self.assertEqual(calculate.call_count,1)
            self.assertEqual(expanded['months']['2021-01'],initial['months']['2021-01'])
            add('2020-12',['2020-12-31'],'dec2',bump=1)
            revised = sync_formulas(settings,freeze('revision'))[key]
            self.assertNotEqual(revised['months']['2021-01'],initial['months']['2021-01'])
            self.assertEqual(revised['months']['2021-02'],expanded['months']['2021-02'])
            self.assertEqual(formula_catalog(settings,first)[key],initial)
            with patch.object(market_formula_store,'_publish_month',side_effect=AssertionError('完整任务应快返')):
                self.assertEqual(sync_formulas(settings,first)[key],initial)
            add('2021-03',['2021-03-01'],'mar')
            with patch.object(market_formula_store,'_engine',return_value='updated'):
                migrating = sync_formulas(settings,freeze('migration'))[key]
                self.assertEqual(migrating['state'],'requires_migration')
                self.assertEqual(migrating['months'],revised['months'])
            with (warehouse/part['data']['path']).open('ab') as handle:
                handle.write(b'tamper')
            months['2020-12'] = contents(first)['months']['2020-12']
            next_market = freeze('new-inputs')
            with self.assertRaisesRegex(RuntimeError,'哈希'):
                sync_formulas(settings,next_market)
            self.assertEqual(formula_catalog(settings,next_market)[key]['state'],'failed')


if __name__ == '__main__':
    unittest.main()
