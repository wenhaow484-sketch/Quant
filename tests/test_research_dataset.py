"""合成样本核验日期跨度、未来隔离与困难证券；不证明真实市场完整性。"""
import unittest
from types import SimpleNamespace

import numpy as np
import pandas as pd

from quant_core.research_dataset import (FEATURE_COLUMNS, build_research_dataset, build_universe,
    compare_return_versions, is_shsz_ashare, market_returns, resolve_observations,
    select_topk, temporal_training_mask, value_topk)
from quant_core.research_sample import ResearchSampleProvider, research_requests
from quant_core.provider import ProviderError


def observation(frame, evidence='synthetic', observed='2024-01-01T00:00:00Z'):
    return frame.assign(evidence_id=evidence, observed_at=observed)


class ResearchDatasetTests(unittest.TestCase):
    def setUp(self):
        self.dates = pd.bdate_range('2023-01-02', periods=80)
        self.symbols = ['000001.SZ', '600000.SH']
        keys = pd.MultiIndex.from_product([self.symbols, self.dates], names=['stock_code', 'trade_date']).to_frame(index=False)
        self.post = observation(keys.assign(close=np.tile(np.arange(100., 180.), 2)), 'post')
        self.plain = observation(keys.assign(open=10., close=10., volume=100., amount=1000., limit_up=11., limit_down=9.), 'plain')
        self.suspended = observation(keys.assign(is_suspended=False), 'suspension')
        self.st = observation(keys.assign(is_st=False), 'st')
        self.trade = observation(keys, 'trade')
        self.coverage = pd.DataFrame({'trade_date': self.dates, 'trade_market_response': True, 'suspended_market_response': True})
        self.universe = build_universe(self.trade, self.suspended, self.st, self.coverage)

    def build(self, **kwargs):
        params = dict(post=self.post, plain=self.plain, suspended=self.suspended, st=self.st,
                      universe=self.universe, calendar=self.dates, symbols=self.symbols,
                      start=self.dates[0], end=self.dates[-1], data_cutoff=self.dates[-1])
        params.update(kwargs)
        return build_research_dataset(**params)

    def test_calendar_aligned_twenty_session_features_and_labels(self):
        data = self.build()
        row = data.loc[data.stock_code.eq('000001.SZ')].iloc[20]
        self.assertAlmostEqual(row.mom_20, .2)
        self.assertAlmostEqual(row.label_20, 140 / 120 - 1)
        self.assertEqual(row.label_end_date_20, self.dates[40])
        self.assertEqual(row.label_available_date_20, self.dates[41])
        self.assertEqual(row.decision_date, self.dates[21])
        self.assertEqual(len(data), 160)

    def test_missing_bar_cannot_shorten_market_horizon_or_be_filled(self):
        broken = self.post.drop(self.post.index[10])
        data = self.build(post=broken)
        group = data.loc[data.stock_code.eq('000001.SZ')]
        self.assertTrue(pd.isna(group.iloc[20].mom_20))
        self.assertTrue(pd.isna(group.iloc[0].label_20))
        self.assertEqual(group.iloc[0].label_status_20, 'missing_price_window')
        self.assertTrue(pd.isna(group.iloc[10].close_post))
        self.assertEqual(len(data), 160)

    def test_future_price_change_cannot_change_past_features(self):
        changed = self.post.copy()
        changed.loc[changed.trade_date.ge(self.dates[60]), 'close'] *= 10
        a, b = self.build(), self.build(post=changed)
        mask = a.trade_date.lt(self.dates[60])
        pd.testing.assert_frame_equal(a.loc[mask, FEATURE_COLUMNS], b.loc[mask, FEATURE_COLUMNS])
        self.assertFalse(a.label_20.equals(b.label_20))

    def test_later_uniform_rescaling_preserves_returns_nonuniform_revision_does_not(self):
        later = self.post.copy(); later['close'] *= 3
        report = compare_return_versions(self.post, later, self.dates)
        self.assertTrue(all(r['status'] == 'PASS' and r['pairs'] > 0 for r in report))
        later.loc[later.trade_date.ge(self.dates[50]), 'close'] *= 2
        self.assertTrue(any(r['status'] == 'CHANGED' for r in compare_return_versions(self.post, later, self.dates)))
        short = self.post.loc[self.post.trade_date.isin(self.dates[:5])]
        self.assertTrue(all(r['status'] == 'INSUFFICIENT' for r in compare_return_versions(short, later, self.dates)))

    def test_delisting_labels_are_retained_unknown_not_zero_or_minus_one(self):
        data = self.build(delistings={'000001.SZ': self.dates[50]})
        row = data.loc[data.stock_code.eq('000001.SZ')].iloc[35]
        self.assertTrue(pd.isna(row.label_20))
        self.assertEqual(row.label_status_20, 'delisted_before_horizon')
        self.assertEqual(len(data), 160)
        self.assertTrue(data.keep_existing_position.all())
        self.assertFalse(data.loc[data.stock_code.eq('000001.SZ') & data.trade_date.ge(self.dates[50]), 'entry_candidate'].any())

    def test_cutoff_does_not_use_cached_prices_beyond_available_window(self):
        data = self.build(end=self.dates[50], data_cutoff=self.dates[50])
        row = data.loc[data.stock_code.eq('000001.SZ')].iloc[40]
        self.assertTrue(pd.isna(row.label_20))
        self.assertEqual(row.label_status_20, 'right_censored')

    def test_train_boundary_purges_unrealized_labels(self):
        data = self.build()
        mask = temporal_training_mask(data, self.dates[50], 20)
        self.assertEqual(int(mask.sum()), 18)
        self.assertTrue(data.loc[mask, 'label_available_date_20'].lt(self.dates[50]).all())

    def test_status_union_does_not_mix_st_with_membership_or_tradability(self):
        day = self.dates[0]
        s = self.suspended.copy(); s.loc[s.stock_code.eq('600000.SH') & s.trade_date.eq(day), 'is_suspended'] = True
        ghost = observation(pd.DataFrame({'stock_code': ['600001.SH'], 'trade_date': [day], 'is_st': [False]}), 'ghost')
        universe = build_universe(self.trade, s, pd.concat([self.st, ghost]), self.coverage)
        row = universe.loc[universe.stock_code.eq('600000.SH') & universe.trade_date.eq(day)].iloc[0]
        self.assertTrue(row.membership_overlap)
        self.assertFalse(row.entry_candidate)
        self.assertTrue(row.keep_existing_position)
        self.assertFalse(universe.stock_code.eq('600001.SH').any())

    def test_same_batch_conflicts_fail_identical_rows_collapse_revisions_trace(self):
        original = self.suspended.iloc[:1]
        self.assertEqual(len(resolve_observations(pd.concat([original, original]), ['is_suspended'])), 1)
        with self.assertRaises(ValueError):
            resolve_observations(pd.concat([original, original.assign(is_suspended=True)]), ['is_suspended'])
        new = original.assign(evidence_id='revised', observed_at='2024-02-01T00:00:00Z', is_suspended=True)
        resolved = resolve_observations(pd.concat([original, new]), ['is_suspended'])
        self.assertTrue(resolved.iloc[0].is_suspended)
        self.assertEqual(resolved.iloc[0].evidence_id, 'revised')

    def test_scope_excludes_bshares_funds_indices_bj_and_unknown_segments(self):
        for code in ('000001.SZ', '004001.SZ', '001201.SZ', '600000.SH', '688001.SH', '301001.SZ', '309799.SZ'):
            self.assertTrue(is_shsz_ashare(code))
        for code in ('835185.BJ', '900901.SH', '200002.SZ', '510300.SH', '000300.SH', '689009.SH', '001100.SZ', '309800.SZ', '600000'):
            self.assertFalse(is_shsz_ashare(code))

    def test_unknown_units_do_not_generate_currency_shares_or_turnover(self):
        data = self.build()
        self.assertTrue(data[['volume_shares', 'amount_cny', 'turnover_ratio', 'volume_ratio_5_20']].isna().all().all())
        verified = self.build(unit_contract={'verified': True, 'evidence': 'synthetic unit contract',
                                            'volume_shares_scale': 100, 'amount_cny_scale': 1})
        self.assertEqual(verified.iloc[30].volume_shares, 10000)
        self.assertEqual(verified.iloc[30].volume_ratio_5_20, 1)

    def test_top_four_selection_does_not_use_or_backfill_future_labels(self):
        scores = pd.DataFrame({'stock_code': ['000001.SZ','000002.SZ','000003.SZ','000004.SZ','000005.SZ'],
                               'trade_date': [self.dates[0]]*5, 'score': ['10','9','8','7','6'],
                               'entry_candidate': True, 'label_20': [np.nan,.1,.2,.3,5.]})
        selected = select_topk(scores)
        self.assertEqual(selected.stock_code.tolist(), scores.stock_code.tolist()[:4])
        value = value_topk(selected, scores)
        self.assertEqual(value.iloc[0].missing_weight, .25)
        self.assertTrue(pd.isna(value.iloc[0].research_return))
        partial = select_topk(scores.iloc[:2])
        self.assertEqual(value_topk(partial, scores).iloc[0].cash_weight, .5)

    def test_no_eligible_stocks_means_cash_not_lost_date(self):
        scores = pd.DataFrame({'stock_code':['000001.SZ'], 'trade_date':[self.dates[0]], 'score':[1.], 'entry_candidate':[False], 'label_20':[.5]})
        value = value_topk(select_topk(scores), scores, decision_dates=scores.trade_date)
        self.assertEqual(value.iloc[0].cash_weight, 1)
        self.assertEqual(value.iloc[0].research_return, 0)

    def test_network_scope_stays_fixed_under_standing_http_authorization(self):
        provider = ResearchSampleProvider(SimpleNamespace(base_url='https://pandadata.pandaaiquant.com'))
        for item in research_requests():
            provider._params(item['method'], item['params'])
        self.assertIsNone(provider.max_calls)
        self.assertTrue(provider.allow_http)
        with self.assertRaises(ProviderError):
            provider._params('get_stock_daily_post', {'symbol':'600000.SH','start_date':'20230101','end_date':'20231231'})

    def test_identity_alert_preserves_observation_and_blocks_unverified_entry(self):
        out = build_universe(self.trade, self.suspended, self.st, self.coverage,
                             identity_alerts=[{'stock_code':'000001.SZ','effective_date':str(self.dates[10].date())}])
        affected = out.stock_code.eq('000001.SZ') & out.trade_date.lt(self.dates[10])
        self.assertEqual(len(out), 160)
        self.assertTrue(out.loc[affected, 'identity_warning'].all())
        self.assertFalse(out.loc[affected, 'entry_candidate'].any())

    def test_suspended_exit_is_valuation_label_and_future_status_is_not_feature(self):
        suspended = self.suspended.copy()
        suspended.loc[suspended.trade_date.eq(self.dates[40]), 'is_suspended'] = True
        data = self.build(suspended=suspended)
        row = data.loc[data.stock_code.eq('000001.SZ')].iloc[20]
        self.assertTrue(row.label_exit_suspended_20)
        self.assertTrue(pd.notna(row.label_20))
        self.assertFalse(row.executable_label_verified)
        self.assertNotIn('label_exit_suspended_20', FEATURE_COLUMNS)

    def test_calendar_revision_can_remove_day_and_same_batch_conflict_fails(self):
        from quant_core.research_cache import calendar_from_cache
        first = pd.DataFrame({'nature_date':['20230103'], 'is_trade':[1]})
        revised = first.assign(is_trade=0)
        old = {'evidence_id':'old', 'fetched_at':'2024-01-01T00:00:00Z'}
        new = {'evidence_id':'new', 'fetched_at':'2024-02-01T00:00:00Z'}
        self.assertEqual(len(calendar_from_cache([(first, old),(revised, new)])), 0)
        with self.assertRaises(ValueError):
            calendar_from_cache([(pd.concat([first,revised]), old)])

    def test_cached_response_outside_requested_scope_is_rejected(self):
        from quant_core.research_cache import _observations
        frame = pd.DataFrame({'symbol':['000001.SZ'], 'date':['20230103'], 'close':[10.]})
        meta = {'evidence_id':'test', 'fetched_at':'2024-01-01T00:00:00Z',
                'params':{'symbol':'600000.SH','start_date':'20230103','end_date':'20230103'}}
        with self.assertRaises(ValueError):
            _observations(frame, meta, ['close'])
        meta['params']['symbol']='000001.SZ'; meta['params']['end_date']='20230102'
        with self.assertRaises(ValueError):
            _observations(frame, meta, ['close'])


if __name__ == '__main__':
    unittest.main()
