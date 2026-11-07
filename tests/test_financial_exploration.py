import unittest
from datetime import date
import json

import pandas as pd
import duckdb

from quant_core.financial_exploration import FIELDS, draw
from quant_core.financial_exploration_audit import compare_package
from quant_core.financial_exploration_dataset import process_day,sample_holds
from quant_core.financial_factors import FinancialState
from quant_core.financial_exploration_panel import panel_sql
from quant_core.financial_exploration_assessment import weighted_rates,quality_decision
from quant_core.financial_exploration_experiment import model_features,supervised_inputs,impact_sample
from quant_core.reference_data import validate_request


class ExplorationTests(unittest.TestCase):
    def test_auxiliary_metadata_only_named_symbols_date_and_fields(self):
        p=dict(symbol=['000001.SZ'],date='2026-11-06',fields='symbol')
        validate_request('get_stock_detail',p)
        for bad in (dict(date=None),dict(symbol=[]),dict(fields=[]),dict(fields=['close'])):
            with self.assertRaises(ValueError):
                validate_request('get_stock_detail',p|bad)
    def setUp(self):
        self.states={k:FinancialState(fields=FIELDS) for k in ('tiered','supplier')}
        self.periods={str(p).lower():p for p in pd.period_range('2018q1','2021q4',freq='Q')}

    def step(self, q, day, rows, **options):
        options=dict(exists=True, balanced=True,conflict=False,partial=False,supported=True,
                     guard=None,verified=None,official=None) | options
        o=options
        return process_day(self.states, [('retired-identity',q,date.fromisoformat(day),field,value,o['exists'],
            False,o['balanced'],o['conflict'],o['partial'],o['supported'],o['guard'],o['verified'],
            o['official'] if o['official'] is not None else value,json.dumps(dict(currency='CNY',scope='consolidated',
                accounting_standard=o.get('basis','PRC_CAS'),document_sha256=o.get('doc',q),
                fact_id=field+str(o['official'] if o['official'] is not None else value))))
            for field,value in rows.items()],self.periods)

    def test_ttm_weakest_grade_revisions_and_prefix_stability(self):
        self.step('2019q1','2019-04-20',dict(total_assets=80,net_profit=2,operating_cashflow=4),verified='valid')
        self.step('2019q4','2020-03-15',dict(net_profit=10,operating_cashflow=12),verified='valid')
        initial=self.step('2020q1','2020-04-22',dict(total_assets=120,net_profit=5,operating_cashflow=-1))
        self.assertEqual(initial['tiered_profit'],.13)
        self.assertEqual(initial['tiered_cash'],.07)
        self.assertEqual(initial['tiered_profit_tier'],'supplier_exploratory')
        key=initial['tiered_profit_sources']
        revised=self.step('2019q1','2020-05-10',dict(net_profit=3),verified='valid')
        self.assertEqual(revised['report_period'],'2020q1')
        self.assertEqual(revised['tiered_profit'],.12)
        self.assertEqual(initial['tiered_profit_sources'],key)
        self.assertNotIn('2020-05-10',key)
        retained=self.step('2019q1','2020-06-01',dict(net_profit=None),exists=False,verified='valid',official=3)
        self.assertEqual(revised['tiered_profit_sources'],retained['tiered_profit_sources'])
        self.assertEqual(revised['supplier_profit_sources'],retained['supplier_profit_sources'])
        promoted=self.step('2020q1','2020-07-01',dict(total_assets=120,net_profit=5),verified='valid')
        self.assertEqual(promoted['tiered_profit_tier'],'filing_verified')
        self.assertEqual(promoted['tiered_cash_tier'],'supplier_exploratory')

    def test_ambiguous_scope_conflict_actual_missing_and_official_only(self):
        self.step('2019q4','2020-04-01',dict(total_assets=100))
        event=self.step('2020q4','2021-03-08',dict(net_profit=4,total_assets=100),supported=False)
        self.assertIn('scope_or_unit',event['supplier_profit_status'])
        official=self.step('2020q4','2021-03-12',dict(net_profit=4,total_assets=100),exists=False,verified='valid')
        self.assertEqual(official['tiered_profit'],.04)
        self.assertIsNone(official['supplier_profit'])
        self.assertIsNone(event['tiered_profit'])
        conflict=self.step('2020q4','2021-03-20',dict(net_profit=2),conflict=True)
        self.assertIn('same_day_field_conflict',conflict['tiered_profit_status'])
        missing=self.step('2020q4','2021-04-01',dict(net_profit=None))
        self.assertIn('supplier_field_missing',missing['tiered_profit_status'])
        self.states={k:FinancialState(fields=FIELDS) for k in ('tiered','supplier')}
        no_history=self.step('2021q3','2021-10-25',dict(net_profit=-2))
        self.assertIn('missing_history',no_history['supplier_profit_status'])

    def test_cross_filing_grade_requires_comparable_standards(self):
        self.step('2019q4','2020-04-01',dict(total_assets=100),verified='valid',basis='unknown')
        row=self.step('2020q4','2021-03-12',dict(total_assets=100,net_profit=4),verified='valid')
        self.assertEqual(row['tiered_profit_tier'],'supplier_exploratory')
        self.assertEqual(row['supplier_profit_sources'],row['tiered_profit_sources'])

    def test_probability_design_replays_and_keeps_direction_separate(self):
        data=pd.DataFrame([dict(security_id=str(i),stratum='rare' if i==0 else 'common') for i in range(35)])
        left=draw(data,'2020q2','forward','frozen',4)
        self.assertEqual(left,draw(data.iloc[::-1],'2020q2','forward','frozen',4))
        self.assertEqual(len(left),4)
        self.assertAlmostEqual(sum(x['weight'] for x in left),35)
        self.assertNotEqual([x['security_id'] for x in left],
                            [x['security_id'] for x in draw(data,'2020q2','reverse','frozen',4)])

    def test_directory_omission_and_no_document_stay_in_the_sample(self):
        p=dict(arm='reverse',day=None,period='2020q2')
        self.assertEqual(compare_package(p,[],[])['outcome'],'undetermined')
        item=dict(quarter='2020q2',announced_on='2020-08-22',kind='report',sha256='test',url='fixture')
        facts=[dict(field=f,report_period='2020q2',amount_cny=-110 if f!='total_assets' else 1500,
                    column='current',scope='consolidated',currency='CNY',currency_confirmation='explicit',
                    original_unit='元',pdf_page=4,period_basis='instant' if f=='total_assets' else 'ytd') for f in FIELDS]
        docs=[dict(item=item,status='read',facts=facts)]
        lost=compare_package(p,docs,[])
        self.assertEqual(lost['outcome'],'confirmed_error')
        self.assertTrue(lost['material'])
        row=dict(report_period='2020q2',supplier_day='2020-08-22',version_id='v',**{x['field']:x['amount_cny'] for x in facts})
        self.assertEqual(compare_package(p,docs,[row])['outcome'],'matched')
        facts[0]['currency_confirmation']='needs_prior_cny'
        self.assertEqual(compare_package(p,docs,[row])['outcome'],'undetermined')

    def test_two_clocks_stale_and_delisted_candidate_denominator(self):
        dates=dict(train_start='2021-01-01T00:00:00+08:00',validation_start='2022-01-01T00:00:00+08:00',
                   diagnostic_start='2023-01-01T00:00:00+08:00',diagnostic_end='2024-01-01T00:00:00+08:00')
        with duckdb.connect() as con:
            con.execute("SET TimeZone='Asia/Shanghai'")
            con.execute("""CREATE TABLE anchor AS SELECT id AS security_id,id AS stock_code,d::DATE AS trade_date,
                (d || ' 15:01:00+08:00')::TIMESTAMPTZ AS feature_available_at,
                (d::DATE+1)::TIMESTAMP AT TIME ZONE 'Asia/Shanghai' AS earliest_decision_at,
                true AS entry_candidate,true AS features_valid FROM (VALUES ('retired'),('missing')) t(id)
                CROSS JOIN (VALUES ('2021-03-01'),('2021-03-02'),('2021-03-05'),('2021-07-05')) days(d)""")
            con.execute("CREATE TABLE meta AS SELECT 'retired' AS stock_code,'unknown' AS industry,'risk_or_delisted' AS stratum")
            fields=','.join(f"1.0 AS {k}_{f},'valid' AS {k}_{f}_status,'supplier_exploratory' AS {k}_{f}_tier"
                            for k in ('supplier','tiered') for f in ('profit','cash'))
            con.execute("""CREATE TABLE events AS SELECT 'retired' AS security_id,DATE '2021-03-01' AS day,
                DATE '2020-12-31' AS report_end,'2020q4' AS report_period,TIMESTAMPTZ '2021-03-02 00:00:00+08' AS normal_at,
                TIMESTAMPTZ '2021-03-05 00:00:00+08' AS delayed_at,"""+fields)
            con.execute("""CREATE TABLE strict AS SELECT security_id,report_period,report_end,delayed_at AS usable_from,
                1.0 AS net_profit_to_assets_ttm,'valid' AS net_profit_to_assets_ttm_status,
                1.0 AS operating_cash_to_assets_ttm,'valid' AS operating_cash_to_assets_ttm_status FROM events""")
            frame=con.execute(panel_sql(dates,183)).df()
            self.assertEqual(len(frame),8)
            retired=frame.loc[frame.security_id.eq('retired')]
            self.assertEqual(retired.supplier_profit.notna().tolist(),[False,True,True,False])
            self.assertEqual(retired.strict_profit.notna().tolist(),[False,False,True,False])
            self.assertEqual(retired.delay4_profit.notna().tolist(),[False,False,True,False])
            self.assertEqual(retired.supplier_profit_status.iloc[-1],'stale_report')
            self.assertTrue(frame.loc[frame.security_id.eq('missing'),'supplier_profit'].isna().all())

    def test_block_before_labels_and_frozen_numeric_vs_missing_contrast(self):
        with self.assertRaises(ValueError):
            model_features(None,'B',decision={'status':'blocked'})
        valid=dict(status='eligible_for_frozen_exploration',reasons=[])
        frame=pd.DataFrame(dict(mom_5=[1,2],mom_10=[1,2],mom_20=[1,2],supplier_profit=[1.,None],
            supplier_cash=[None,2.],filing_reviewed=[True,False],scorable=[True,True],
            label_open_post_20=[.1,.2],label_open_post_valid_20=[True,True]))
        t=pd.Timestamp('2021-01-05T15:01:00+08:00')
        frame['feature_available_at']=t
        frame['earliest_decision_at']=t+pd.Timedelta(days=1)
        cutoff=t+pd.Timedelta(days=40)
        frame['label_open_post_available_at_20']=[cutoff-pd.Timedelta(seconds=1),cutoff]
        for cell in ('A','B','C'):
            X,y=supervised_inputs(frame,cell,t,cutoff,valid)
            self.assertEqual(list(X.index),[0])
            self.assertEqual(list(y),[.1])
            self.assertNotIn('filing_reviewed',X)
        self.assertEqual(model_features(frame,'C',decision=valid).cash_available.tolist(),[0,1])
        paired=pd.DataFrame({'paired_prediction_change':[4,4,1,0,-1,-3]})
        self.assertEqual([r['paired_prediction_change'] for r in impact_sample(paired,'paired_prediction_change',1)],[4,4,-3])

    def test_gate_keeps_unknown_issuers_and_cluster_weights(self):
        props=dict(amount_error=False,material=False,omitted=False,timing=False,missing_field=False,unchanged_absent=False)
        rows=[dict(props,security_id='a',weight=8.,judgeable=False,unknown=True),
              dict(props,security_id='a',weight=1.,judgeable=True,unknown=False),
              dict(props,security_id='b',weight=1.,judgeable=True,unknown=False)]
        r=weighted_rates(rows)
        self.assertEqual(r['judgeable']['weighted'],.2)
        self.assertLess(r['kish_issuer_n'],2)
        self.assertEqual(r['material_identification_bounds'],[0,.8])
        gate=dict(min_judgeable_weighted_each_direction=.8,max_confirmed_material_error_upper_95=.05,
                  max_omitted_first_or_changed_upper_95=.05,unresolved_critical_early_value=0,repeat_systematic_issuers=2)
        self.assertEqual(quality_decision({'forward':r,'reverse':r},gate,0,{})['status'],'blocked')

    def test_missing_repeat_is_distinct_from_changed_official_amount(self):
        class LocalReader:
            def json(self,value):
                return value
        detail=dict(period='2020q4',day='2021-09-15',field='net_profit',original_cny=-7.5,status='omitted_current_or_changed')
        package=dict(package={'security_id':'old'},review={'details':[detail,detail|dict(field='operating_cashflow')]})
        with duckdb.connect() as con:
            con.execute("""CREATE TABLE raw AS SELECT 'old' AS security_id,'2020q4' AS report_period,
                DATE '2021-04-10' AS announced_on,-7.5::DOUBLE AS net_profit,12.0::DOUBLE AS operating_cashflow""")
            hold=sample_holds(con,LocalReader(),{'packages':[package]},dict(first_period='2018q1',last_period='2026q3'))
            self.assertEqual(hold.field.tolist(),['operating_cashflow'])
