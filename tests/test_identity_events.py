"""合成证券、日历和报价。验证通用规则及旧发布的不变性。"""
import copy
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.bulk_capacity import PLAIN_FIELDS, PRICE_METHODS
from quant_core.identity_events import POLICY, apply_intervals, load_interval_event, validate_intervals, verify_switch_prices
from quant_core.identity_lifecycle_audit import apply_status_patch, delisting_status_changes
from quant_core.return_identity import identity_dates, identity_tables


class IdentityEventsTests(unittest.TestCase):
    def setUp(self):
        self.days = pd.bdate_range('2024-12-02', periods=55)
        self.switch = self.days[26]
        self.old, self.new = '300901.SZ', '300902.SZ'
        self.intervals = [
            dict(stock_code=self.old, security_id='SZSE:synthetic', start='2024-12-02',
                 end=self.switch.date().isoformat(), evidence_id='synthetic-proof'),
            dict(stock_code=self.new, security_id='SZSE:synthetic', start=self.switch.date().isoformat(),
                 end='2025-03-01', evidence_id='synthetic-proof'),
        ]

    def quotes(self, overlap):
        frames = {}
        prior = self.days[self.days.get_loc(self.switch)-1]
        dates = ([prior], [prior, self.switch] if overlap else [self.switch])
        for code, dates_for_code in zip((self.old, self.new), dates):
            index = pd.DatetimeIndex(dates_for_code)
            plain = pd.DataFrame({col: 10. for col in PLAIN_FIELDS}, index=index)
            if self.switch in index:
                plain.loc[self.switch, ['open', 'high', 'close']] = 11.
            frames[PRICE_METHODS[0], code] = plain
            frames[PRICE_METHODS[1], code] = plain[['open', 'close']] * 2.
            frames['get_st_list', code] = pd.DataFrame({'is_st': False}, index=index)
            frames['get_suspended_list', code] = pd.DataFrame({'is_suspended': False}, index=index)
        return frames

    def test_switch_with_and_without_duplicate_raw_rows(self):
        for overlap in (False, True):
            frames = self.quotes(overlap)
            result = verify_switch_prices(frames, self.old, self.new, self.switch, self.days)
            self.assertEqual(result['independent_overlap_days'], int(overlap))
        frames['get_st_list', self.new].iloc[0, 0] = True
        with self.assertRaisesRegex(ValueError, '冲突'):
            verify_switch_prices(frames, self.old, self.new, self.switch, self.days)

    def test_load_event_rechecks_documents_and_independent_quote_artifacts(self):
        frames = self.quotes(False)
        raw = [{'key': key} for key in frames]
        event = {'kind': POLICY, 'status':'verified', 'event_type':'continuous_code_change',
            'official': {'synthetic': True}, 'continuity_basis': 'synthetic continuous rights',
            'security_type':'ordinary_a', 'same_issuer':True, 'share_carryover':True,
            'exchange':'SZ', 'effective_date':self.switch.date().isoformat(),
            'intervals':self.intervals, 'calendar':'calendar', 'independent_raw':raw,
            'checks':verify_switch_prices(frames, self.old, self.new, self.switch, self.days),
            'source_versions':['core']}
        ref = {'sha256':'synthetic-digest'}
        docs = {'calendar': {'trading_dates':self.days.strftime('%Y-%m-%d').tolist()}, 'core':{}}
        def read_raw(_, probe):
            method, code = probe['key']
            frame = frames[method, code].assign(symbol=code, date=lambda f: f.index.strftime('%Y%m%d'))
            return frame, {'method':method, 'batch_id':method+code, 'params':{'symbol':[code]}}
        with (patch('quant_core.identity_events.read_json_reference', side_effect=lambda _, r: event if r == ref else docs[r]),
              patch('quant_core.identity_events.official_evidence') as source,
              patch('quant_core.identity_events.read_reference', side_effect=read_raw)):
            result = load_interval_event(None, ref)
            source.assert_called_once()
            self.assertTrue(all(r['evidence_id'] == ref['sha256'] for r in result))
            event['share_carryover'] = False
            with self.assertRaisesRegex(ValueError, '连续权益'):
                load_interval_event(None, ref)

    def test_interval_return_windows_cross_year_and_keep_unrelated_rows(self):
        from quant_core.cross_month import build_cross_month
        from quant_core.open_returns import build_open_labels

        idx = list(range(len(self.days)))
        listed = pd.DataFrame({
            'stock_code': [self.old if d < self.switch else self.new for d in self.days],
            'trade_date': self.days, 'security_id': 'SZSE:synthetic', 'identity_resolution_id': 'synthetic-proof',
            'identity_warning': False, 'entry_candidate': True, 'is_st': False, 'is_suspended': False,
            'close_post': [100 + i for i in idx],
        })
        normal = listed.assign(stock_code='000001.SZ', security_id='000001.SZ', identity_resolution_id=None,
                               close_post=[80 + i for i in idx])
        source = pd.concat([listed, normal], ignore_index=True).assign(raw_batch_id='synthetic')
        tables = {k: source for k in ('universe', 'daily_prices', 'adjusted_close', 'status_daily')}
        tables['post_open'] = source.assign(open_post=source.close_post * 2, open_post_verified=True)
        versions = [{'period': p} for p in ('2024-12', '2025-01', '2025-02')]
        evidence = {'intervals': self.intervals, 'references': [{'synthetic': True}]}
        coverage = [{'periods': [a['period'], b['period']], 'symbols': [self.old, self.new, '000001.SZ']}
                    for a,b in zip(versions, versions[1:])]
        base, _ = build_cross_month(tables, self.days, target_period='2025-01', source_versions=versions)
        features, _ = build_cross_month(tables, self.days, target_period='2025-01', source_versions=versions, identity_evidence=evidence)
        labels, _ = build_open_labels(features, tables, self.days, target_period='2025-01', source_versions=versions,
                                      bridge_coverage=coverage, identity_evidence=evidence)
        for day in (self.switch, self.days[24]):
            row = labels.loc[labels.trade_date.eq(day) & labels.security_id.eq('SZSE:synthetic')].iloc[0]
            i = self.days.get_loc(day)
            for h in (5, 10, 20):
                self.assertAlmostEqual(row[f'mom_{h}'], (100+i)/(100+i-h)-1)
                self.assertAlmostEqual(row[f'label_open_post_{h}'], (101+i+h)/(101+i)-1)
            self.assertTrue(row.entry_candidate)
        fields = ['stock_code', 'trade_date', 'mom_5', 'mom_10', 'mom_20', 'entry_candidate']
        pd.testing.assert_frame_equal(base.loc[base.stock_code.eq('000001.SZ'), fields].reset_index(drop=True),
                                     features.loc[features.stock_code.eq('000001.SZ'), fields].reset_index(drop=True))

    def test_wrong_code_date_and_unproven_claim_fail_closed(self):
        rows = pd.DataFrame({'stock_code':[self.old,self.new], 'trade_date':[self.switch,self.switch],
            'identity_warning':False, 'security_id':'SZSE:synthetic', 'identity_resolution_id':'synthetic-proof'})
        with self.assertRaisesRegex(ValueError, '未经核验日期'):
            identity_tables({'universe':rows}, {'intervals':self.intervals})
        rows.loc[0, 'trade_date'] = self.days[22]
        rows.loc[1, 'identity_resolution_id'] = 'unrelated'
        with self.assertRaisesRegex(ValueError, '哈希'):
            identity_tables({'universe':rows}, {'intervals':self.intervals})

    def test_code_reuse_is_a_distinct_nonoverlapping_identity(self):
        events = copy.deepcopy(self.intervals)
        events.append(events[0] | {'security_id':'SZSE:different','start':'2025-02-15','end':'2025-03-01'})
        validate_intervals(events)
        rows = pd.DataFrame({'stock_code':[self.old,self.old], 'trade_date':[self.days[22],pd.Timestamp('2025-02-17')],
            'identity_warning':False,'security_id':['SZSE:synthetic','SZSE:different'],
            'identity_resolution_id':'synthetic-proof','_return_id':self.old,'_return_identity_evidence':None})
        apply_intervals(rows, events)
        self.assertEqual(rows._return_id.tolist(), ['SZSE:synthetic','SZSE:different'])
        events[-1]['start'] = '2024-12-23'
        with self.assertRaisesRegex(ValueError,'重叠'):
            validate_intervals(events)

    def test_lifecycle_dates_include_start_exclude_end_and_resolve_adjacent_reuse(self):
        first, second = self.intervals
        start, end = first['start'], first['end']
        evidence = {'intervals':self.intervals}
        for day, expected in ((start, first['security_id']), ('2024-12-01', self.old), (end, self.old)):
            self.assertEqual(identity_dates({self.old:day}, evidence), {expected:day})
        self.assertEqual(identity_dates({self.new:end}, evidence), {second['security_id']:end})
        reuse = first | {'start':end, 'end':'2025-04-01', 'security_id':'SZSE:reuse'}
        evidence['intervals'] = [first, second, reuse]
        self.assertEqual(identity_dates({self.old:end}, evidence), {reuse['security_id']:end})
        self.assertEqual(identity_dates({self.old:reuse['end']}, evidence), {self.old:reuse['end']})

    def test_same_code_rename_does_not_trigger_mapping(self):
        rows = pd.DataFrame({'stock_code':['000001.SZ']*2, 'trade_date':self.days[:2], 'short_name':['旧名','新名']})
        self.assertIs(identity_tables({'universe':rows}, None)['universe'], rows)

    def test_delisting_patch_only_changes_null_reason(self):
        frame = pd.DataFrame({'stock_code':[self.old], 'trade_date':[self.days[20]], 'entry_candidate':[True],
                              'features_valid':[True]})
        for h in (5,10,20):
            frame[f'label_open_post_{h}'] = float('nan')
            frame[f'label_open_post_valid_{h}'] = False
            frame[f'label_open_post_exit_date_{h}'] = self.days[21+h]
            frame[f'label_open_post_status_{h}'] = 'unknown_window_status'
        patch = delisting_status_changes(frame, self.switch, self.days).assign(mart_sha256='immutable-base')
        out = apply_status_patch(frame, patch, 'immutable-base')
        original_status = [f'label_open_post_status_{h}' for h in (5,10,20)]
        pd.testing.assert_frame_equal(out.drop(columns=original_status), frame.drop(columns=original_status))
        self.assertTrue(out[original_status].eq('delisted_by_planned_exit').all(axis=None))
        self.assertTrue(frame[original_status].eq('unknown_window_status').all(axis=None))
        pd.testing.assert_frame_equal(out, apply_status_patch(frame, patch, 'immutable-base'))
        frame['label_open_post_5'] = .10
        with self.assertRaisesRegex(ValueError,'有效收益'):
            delisting_status_changes(frame, self.switch, self.days)
