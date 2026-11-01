"""离线预算分清日历事实、六月量测形状和新月未知分母。"""
import unittest

import test_market_month as fixtures
from quant_core.monthly_forecast import forecast_month


class MonthlyForecastTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.MarketMonthTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.measured={'stocks':5028,'security_days':100160,'sessions':20,'core_parquet_bytes':4391627,
            'profiles':{method:{'rows':100160,'response_body_bytes':3000000,'raw_parquet_bytes':3000000,'measured_http_rows':100160}
            for method in ('get_stock_daily','get_stock_daily_post','get_suspended_list','get_st_list')}}

    def test_normal_budget_and_assumptions_are_explicit(self):
        plan,_=self.fixture.plan()
        report=forecast_month(plan,self.measured)
        self.assertEqual(report['normal_new_business_calls_estimate'],23)
        self.assertEqual(report['failure_split_and_retry_reserve_estimate'],77)
        self.assertEqual(report['market_sessions_verified'],20)
        self.assertEqual(report['stock_pool_status'],'NOT_DISCOVERED')
        self.assertIn('assumption',report['basis']['trade_response'])
        self.assertFalse(report['execution_authorized'])

    def test_july_batch_stays_under_twenty_thousand_security_days(self):
        plan,_=self.fixture.plan(7)
        report=forecast_month(plan,self.measured)
        self.assertEqual(report['batch_size'],952)
        self.assertLessEqual(report['batch_size']*report['market_sessions_verified'],20000)

    def test_missing_calendar_does_not_invent_request_count(self):
        plan,_=self.fixture.plan(caches={'calendar':None,'trade':[],'prices':[]})
        report=forecast_month(plan,self.measured)
        self.assertEqual(report['status'],'PENDING_CALENDAR')
        self.assertNotIn('normal_new_business_calls_estimate',report)

    def test_open_field_profile_counts_its_verified_batch_and_extra_field_traffic(self):
        plan,_=self.fixture.plan();plan['post_fields']=['symbol','date','open','close']
        report=forecast_month(plan,self.measured)
        self.assertEqual(report['batch_size_by_method']['get_stock_daily_post'],1000)
        self.assertEqual(report['body_calls_estimate']['get_stock_daily_post'],6)
        self.assertEqual(report['independent_checks'],2)
        self.assertEqual(report['open_field_traffic_multiplier_assumption'],1.5)
        self.assertEqual(report['normal_new_business_calls_estimate'],23)

    def test_forecast_keeps_old_reference_budget_without_blocking_projected_body(self):
        plan,_=self.fixture.plan(budget=20)
        report=forecast_month(plan,self.measured)
        self.assertGreater(report['normal_new_business_calls_estimate'],20)
        self.assertFalse(report['budget_enforced'])


if __name__=='__main__':unittest.main()
