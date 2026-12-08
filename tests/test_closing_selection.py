"""The close sheet uses exchange sessions, frozen lists and explicitly registered holdings."""
import json
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core import closing_selection as picks
from quant_core.closing_holdings import compare_holdings, holdings_as_of, parse_codes, save_holdings
from quant_core.lab_store import LabStore
from quant_core.market_factor_store import save_partition, write_object
from quant_core.market_formula import compile_formula
from quant_core.stock_pools import FULL, MAIN, allowed, pool_ranks
from quant_core.stock_names import _observe, _resolve, annotate
from quant_core.universe_rules import CHINA_TZ


EXPR = '-log(rolling_mean(amount_cny,20))'


@contextmanager
def holding_publications(day, sessions, now):
    close = {'as_of': day}
    archive = {'as_of': day}
    calendar = {'dates': sessions, 'tracking_from': sessions[0], 'through': now.date().isoformat()}
    with patch('quant_core.closing_holdings.closing_update.latest', return_value=close), \
            patch('quant_core.closing_holdings.closing_selection.latest', return_value=archive), \
            patch('quant_core.closing_holdings.closing_update.plan', return_value=calendar), \
            patch('quant_core.closing_freshness.datetime') as clock:
        clock.now.return_value = now
        yield close, archive, calendar, clock


def sample(days, n=12):
    return pd.DataFrame([dict(stock_code=f'600{i:03}.SH', security_id=f'id-{i:02}', trade_date=pd.Timestamp(d),
        entry_candidate=True, is_st=False, is_suspended=False, identity_warning=False, units_verified=True,
        trade_status_native='0', amount_cny=float(100 + i), post_chain='same', open=10., close=11.,
        pre_close=9., limit_up=12., volume_shares=1000.) for i in range(n) for d in days])


class ClosingSelectionTests(unittest.TestCase):
    def test_permission_precedes_top_ten_and_names_cannot_change_scores(self):
        days = pd.bdate_range('2025-02-03',periods=20)
        frame = sample(days,18)
        frame['stock_code'] = frame.stock_code.replace({f'600{i:03}.SH':f'688{i:03}.SH' for i in range(7)})
        frame.loc[frame.stock_code.eq('600010.SH'),'amount_cny'] = 109.
        formula = compile_formula(EXPR)
        full = picks.rank_close(formula,frame,days)
        named = picks.rank_close(formula,frame.assign(name='ST 人工注释'),days)
        pd.testing.assert_frame_equal(full,named,check_exact=True)
        restricted = pool_ranks(full,MAIN)
        self.assertEqual(restricted['rank'].tolist(),list(range(1,12)))
        self.assertEqual(restricted.stock_code.to_list(),full.stock_code.to_list()[7:])
        self.assertEqual(restricted.iloc[0].score,full.iloc[7].score)
        self.assertEqual(pool_ranks(full,FULL)['rank'].max(),18)
        for code in ['002001.SZ','302132.SZ','605001.SH']:
            self.assertTrue(allowed(code,MAIN))
        for code in ['688001.SH','689009.SH','920001.BJ','900900.SH']:
            self.assertFalse(allowed(code,MAIN))
        snapshot = {'codes':['688001.SH',restricted.iloc[4].stock_code]}
        previous = restricted.assign(rank=2)
        self.assertEqual([c['state'] for c in compare_holdings(snapshot,restricted,previous,MAIN)],
                         ['outside_permission','fell_out'])

    def test_aliases_latest_verified_name_and_ambiguous_observations(self):
        ids = {'300114.SZ':'common','302132.SZ':'common','600001.SH':'retired','600002.SH':None}
        obs = {}
        for row in [('300114.SZ','2020-01-01','旧名'),('302132.SZ','2026-03-11','新名'),
                    ('600001.SH','2016-03-01','最后简称'),('600002.SH','2025-01-01','同码待核')]:
            _observe(obs,*row)
        names = _resolve(ids,obs)
        self.assertEqual(annotate('300114.SZ',names),'300114.SZ（新名）')
        self.assertEqual(annotate('600001.SH',names),'600001.SH（最后简称）')
        self.assertEqual(annotate('600002.SH',names),'600002.SH（简称待核）')
        _observe(obs,'302132.SZ','2026-03-11','冲突简称')
        self.assertIsNone(_resolve(ids,obs)['300114.SZ'])

    def test_exact_ties_flags_and_contiguous_market_sessions(self):
        days = pd.bdate_range('2025-02-03', periods=20)
        frame = sample(days, 8)
        frame.loc[frame.stock_code.eq('600001.SH'), ['security_id','amount_cny']] = ['first',100.]
        frame.loc[frame.stock_code.eq('600002.SH') & frame.trade_date.eq(days[4]), 'is_suspended'] = True
        frame.loc[frame.stock_code.eq('600003.SH') & frame.trade_date.eq(days[-1]), 'is_st'] = True
        frame.loc[frame.stock_code.eq('600004.SH') & frame.trade_date.eq(days[0]), 'units_verified'] = False
        frame = frame.loc[~(frame.stock_code.eq('600005.SH') & frame.trade_date.eq(days[2]))]
        frame.loc[frame.stock_code.eq('600006.SH') & frame.trade_date.eq(days[-1]), 'identity_warning'] = True
        ranks = picks.rank_close(compile_formula(EXPR), frame.sample(frac=1, random_state=42), days)
        good = ranks.dropna(subset='rank')
        self.assertEqual(good.stock_code.tolist(), ['600001.SH','600000.SH','600007.SH'])
        self.assertEqual(good['rank'].tolist(), [1,2,3])
        self.assertAlmostEqual(good.mean_amount_cny.iloc[0], 100.)
        self.assertEqual(len(ranks), 8)

    def test_quote_returns_keep_original_misses_and_halts(self):
        bars = sample(['2025-02-03'], 5)
        bars.loc[1, 'is_suspended'] = True
        bars.loc[2, ['open','limit_up']] = [12.,12.]
        bars.loc[3, 'pre_close'] = float('nan')
        bars.loc[4, 'volume_shares'] = 0.
        top = [dict(stock_code=f'600{i:03}.SH',rank=i+1) for i in range(6)]
        review = picks.mark_previous(top, bars)
        self.assertEqual([r['stock_code'] for r in review['rows']], [r['stock_code'] for r in top])
        self.assertEqual([r['quote_state'] for r in review['rows']],
                         ['quoted','suspended','limit_up_open','price_pending','volume_pending','missing'])
        self.assertAlmostEqual(review['summary']['intraday']['mean'], (.1 + 11/12-1 + .1)/3)
        self.assertAlmostEqual(review['summary']['daily']['mean'], 11/9-1)
        self.assertEqual([review['summary'][k]['valid'] for k in ('intraday','daily')], [3,2])
        self.assertIsNone(review['rows'][1]['daily'])

        # 同代码不同 security_id 必须标记 identity_pending，绝不算出虚假收益
        mismatch_review = picks.mark_previous(
            [dict(stock_code='600000.SH', security_id='id-different', rank=1)],
            bars,
        )
        self.assertEqual(mismatch_review['rows'][0]['quote_state'], 'identity_pending')
        self.assertIsNone(mismatch_review['rows'][0]['intraday'])
        self.assertIsNone(mismatch_review['rows'][0]['daily'])

        # 集合竞价截止为 09:25 CST，09:27 不得判定为开盘前留档
        from quant_core.forward_campaign import auction_cutoff

        self.assertFalse(pd.Timestamp('2025-02-04T09:27:00+08:00') < auction_cutoff('2025-02-04'))
        self.assertTrue(pd.Timestamp('2025-02-04T09:24:59+08:00') < auction_cutoff('2025-02-04'))

    def test_holdings_registration_as_of_and_distinct_crossings(self):
        with TemporaryDirectory() as tmp, patch('quant_core.lab_store.PROJECT_ROOT', Path(tmp)):
            store = LabStore(SimpleNamespace(warehouse=Path(tmp)/'data'))
            self.assertIsNone(holdings_as_of(store,'2025-02-04'))
            self.assertEqual(parse_codes('000001.sz，600000 600000.SH\n000002'), ['000001.SZ','000002.SZ','600000.SH'])
            with self.assertRaises(ValueError):
                save_holdings(store,'2025-02-04','920001.BJ',0)
            with holding_publications('2025-02-04', ['2025-02-04'], datetime(2025,2,4,21,tzinfo=CHINA_TZ)):
                save_holdings(store,'2025-02-04','600000 600001 600002 600003',0)
            self.assertIsNone(holdings_as_of(store,'2025-02-03'))
            original = holdings_as_of(store,'2025-02-05')
            prior = sample(['2025-02-04'],3).assign(rank=[2,5,4])
            ranks = prior.assign(rank=[5,6,1],status='valid')
            self.assertEqual([c['state'] for c in compare_holdings(original,ranks,prior)],
                             ['fell_out','outside','inside','unranked'])
            absent = compare_holdings(original, ranks.iloc[1:], prior)[0]
            self.assertEqual((absent['state'], absent['previous'], absent['rank']), ('unranked',2,None))
            with holding_publications('2025-02-06', ['2025-02-06'], datetime(2025,2,6,21,tzinfo=CHINA_TZ)):
                save_holdings(store,'2025-02-06','',original['id'])
                self.assertEqual(holdings_as_of(store,'2025-02-07')['codes'], [])
                self.assertEqual(holdings_as_of(store,'2025-02-05'),original)
                with self.assertRaisesRegex(ValueError,'另一页面'):
                    save_holdings(store,'2025-02-06','600004',original['id'])

    def test_holdings_save_rechecks_calendar_pool_publication_and_cutoff(self):
        day, today = '2026-12-01', '2026-12-02'
        now = datetime(2026,12,2,14,tzinfo=CHINA_TZ)
        with TemporaryDirectory() as tmp, patch('quant_core.lab_store.PROJECT_ROOT', Path(tmp)), \
                holding_publications(day, [day,today], now) as (close, archive, cal, clock):
            store = LabStore(SimpleNamespace(warehouse=Path(tmp)/'data'))
            save_holdings(store,day,'600000',0,pool=MAIN)
            original = holdings_as_of(store,day)
            clock.now.return_value = now.replace(hour=21)
            with self.assertRaisesRegex(ValueError,'滞后'):
                save_holdings(store,day,'',original['id'],pool=MAIN)
            cal['through'] = day
            cal['dates'] = [day]
            with self.assertRaisesRegex(ValueError,'日历'):
                save_holdings(store,day,'',original['id'],pool=MAIN)
            close['as_of'] = today
            with self.assertRaisesRegex(ValueError,'日期对齐'):
                save_holdings(store,day,'',original['id'],pool=MAIN)
            archive['as_of'] = today
            cal.update(dates=[day,today], through=today)
            with self.assertRaisesRegex(ValueError,'不能登记'):
                save_holdings(store,day,'',original['id'],pool=MAIN)
            self.assertEqual(holdings_as_of(store,today),original)

    def test_published_lists_survive_retries_revisions_and_missed_days(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = SimpleNamespace(warehouse=root, reports=root/'reports', mart=root/'mart')
            dates = pd.bdate_range('2025-02-03',periods=24).strftime('%Y-%m-%d').tolist()
            history, dates = dates[:20], dates[20:]
            frame = sample(history)
            anchor = save_partition(s,frame,s.mart/'anchor.parquet')
            market = write_object(s,s.reports,dict(months={'2025-02':dict(calendar=history,data=anchor)}))
            admission = write_object(s,s.reports,dict(admitted=[picks.FACTOR],protocol=dict(market=market),
                                                factors={picks.FACTOR:dict(expression=EXPR)}))
            pin = root/'pins.json'
            pin.write_text(json.dumps(dict(market=market,admission=admission)))
            entries = {}
            for d in dates:
                bars = sample([d]).drop(columns=['security_id','post_chain'])
                entries[d] = dict(data=save_partition(s,bars,s.mart/(d+'.parquet')),summary=dict(securities=12))
            close = dict(days=entries, baseline=market, tracking_from=dates[0], published_at=dates[0]+'T07:02Z')
            task = dict(dates=dates[:2], calendars={'2025':{}})
            with (patch.object(picks,'PIN',pin), patch.object(picks.closing_update,'latest',return_value=close),
                  patch.object(picks.closing_update,'plan',return_value=task),
                  patch.object(picks,'_following',side_effect=lambda _, d, __: str((pd.Timestamp(d)+pd.offsets.BDay()).date())),
                  patch.object(picks,'utc_now',return_value=dates[1]+'T13:00Z')):
                first = picks.publish(s)
                a, _ = picks.read_day(s,first,dates[0])
                b, review = picks.read_day(s,first,dates[1])
                self.assertEqual(a['timing'], 'reconstructed')
                self.assertEqual(b['timing'], 'before_open')
                self.assertFalse(review['sealed_before_open'])
                self.assertEqual(len(b['top']),10)
                pools = picks.publish_pools(s)
                own, own_review = picks.read_day(s,pools[MAIN],dates[1])
                self.assertEqual(own['sources']['full_signal'],first['days'][dates[1]]['signal'])
                self.assertNotEqual(own_review['signal'],review['signal'])
                self.assertEqual(own_review['signal'],pools[MAIN]['days'][dates[0]]['signal'])
                self.assertEqual(picks.publish_pools(s)[MAIN],pools[MAIN])
                self.assertEqual(picks.read_ranks(s,b).security_id.iloc[0], 'id-00')
                self.assertEqual(picks.publish(s),first)
                # A revised return or amount may not rewrite what yesterday's archive actually said.
                bars = sample([dates[1]]).drop(columns=['security_id','post_chain']).assign(close=9.,amount_cny=400.)
                entries[dates[1]]['data'] = save_partition(s,bars,s.mart/'revision.parquet')
                changed = picks.publish(s)
                self.assertEqual(changed['days'][dates[1]]['signal'],first['days'][dates[1]]['signal'])
                self.assertEqual(picks.read_day(s,first,dates[1])[1]['summary']['intraday']['advances'],10)
                self.assertEqual(picks.read_day(s,changed,dates[1])[1]['summary']['intraday']['advances'],0)
                task['dates'] = dates
                with patch.object(picks,'utc_now',return_value=dates[-1]+'T13:00Z'):
                    saved_day = entries.pop(dates[2])
                    with self.assertRaisesRegex(ValueError,'缺少交易日'):
                        picks.publish(s)
                    entries[dates[2]] = saved_day
                    final = picks.publish(s)
                self.assertEqual(sorted(final['days']),dates)
                self.assertTrue(picks.read_day(s,final,dates[2])[1]['sealed_before_open'])
                self.assertFalse(picks.read_day(s,final,dates[3])[1]['sealed_before_open'])
