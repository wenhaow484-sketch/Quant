import unittest
from datetime import date
from unittest.mock import patch

import duckdb
import pandas as pd

from quant_core.financial_balance_facts import close_asof, column_dates, contract, fact, restated_column
from quant_core.financial_balance_impact import rank_effect
from quant_core.financial_balance_scope import cutoff_decision
from quant_core.financial_balance_trace import apply_age, apply_document, exposure_events
from quant_core.financial_balance_validation import identical_keys


def paper(day='2021-03-01', amount='100.00', role='original_close', **kwargs):
    item=dict(sha256='a'*64, title='synthetic',url='https://example.invalid/paper',quarter='2020q4')
    args=dict(sid='X',period='2020q4',day=day,role=role,balance_date='2020-12-31',
              amount=amount,unit='元',scope='consolidated',currency='CNY',
              basis='explicitly_restated' if role=='restated_close' else 'as_presented_in_named_statement',item=item,
              page=4,header_page=3,header='2020-12-31 / 2021-01-01',column='current')
    return fact(**(args|kwargs))


class BalanceSourceTests(unittest.TestCase):
    def test_opening_is_not_a_year_end_even_with_the_same_amount(self):
        f=paper(role='adjusted_next_opening',balance_date='2021-01-01')
        self.assertFalse(contract(f))
        self.assertIsNone(close_asof([f], '2022-01-01'))
        self.assertFalse(contract(paper(balance_date='2021-01-01')))

    def test_formal_restatement_and_non_retroactive_append(self):
        old=paper()
        new=paper('2021-06-03','102.00','restated_close')
        opening=paper('2021-06-03','115.00','adjusted_next_opening',balance_date='2021-01-01')
        self.assertIsNone(close_asof([old,new],old['day']))
        for d in ['2021-03-02','2021-06-02','2021-06-03']:
            self.assertEqual(close_asof([old],d),close_asof([opening,new,old],d))
        self.assertEqual(close_asof([new,opening,old],'2021-06-04'),new)
        self.assertEqual(new['usable_from'],'2021-06-04T00:00:00+08:00')

    def test_scope_unit_role_and_same_day_conflict(self):
        old=paper()
        bad=paper(amount='99.99')
        self.assertEqual(close_asof([old,bad],'2021-03-02'),'same_day_close_conflict')
        parent=bad|{'scope':'parent'}
        self.assertEqual(close_asof([parent,old],'2021-03-02'),old)
        self.assertFalse(contract(old|dict(currency='unknown')))
        self.assertFalse(contract(old|dict(unit='unknown')))
        self.assertFalse(contract(old|dict(basis='new_policy_opening')))
        new=paper('2021-03-04','88.20','dated_close_as_presented')
        self.assertEqual(close_asof([old,new],'2021-03-05'),'changed_close_without_revision_link')
        with self.assertRaises(ValueError): close_asof([old,old|{'security_id':'Y'}],'2021-04-01')

    def test_printed_units_confirmation_does_not_refresh_first_time(self):
        precise=paper(amount='1000000.04')
        rounded=paper('2021-04-02','1','dated_close_as_presented',unit='百万元')
        self.assertEqual(close_asof([precise,rounded],'2021-04-03'),precise)
        self.assertEqual(column_dates(['2020年12月31日','项目期末余额期初余额'],2,'2020q4'),['2020-12-31',None])
        self.assertEqual(column_dates(['2020年2019年2019年','附注12月31日12月31日1月1日'],3,'2020q4'),
                         ['2020-12-31','2019-12-31','2019-01-01'])

    def test_restatement_caption_belongs_to_one_column(self):
        from types import SimpleNamespace
        def row(text,x,y):
            return dict(spans=[dict(text=text)],bbox=(x,y,x+80,y+10))
        page=SimpleNamespace(get_text=lambda _:dict(blocks=[dict(lines=[row('2020年12月31日',10,10),
            row('2019年12月31日',180,10),row('（经重述）',180,24)])]))
        self.assertIsNotNone(restated_column(page,'2019-12-31'))
        self.assertIsNone(restated_column(page,'2020-12-31'))

    def test_first_supplier_value_wrong_and_identical_repetitions(self):
        # Both the original and next-year opening are witnessed. Supply starts with the latter;
        # a later same-value repeat or if_adjusted flag cannot turn it into a period end.
        fields=[]
        def add(q,day,f,v,flag=0):
            fields.append(dict(security_id='X',report_period=q,day=date.fromisoformat(day),field=f,native_value=v,
                supplier_versions=['raw'],supplier_flags=[flag],bad_date=False,balance_ok=True,same_day_conflict=False,
                partial=False,supported=True,field_guard='',strict_status='',strict_value=None,strict_proof=None))
        add('2019q4','2020-03-01','total_assets',80.)
        for f,v in [('net_profit',16.),('operating_cashflow',18.),('total_assets',120.)]: add('2020q4','2021-03-01',f,v)
        add('2020q4','2021-04-01','total_assets',120.,1)
        add('2020q4','2021-08-01','total_assets',140.,1)  # unverified new native value
        current=paper()
        case=dict(security_id='X',period='2020q4',field='total_assets',supplier_values=[120.],original_cny=100.)
        with duckdb.connect() as con:
            from tempfile import TemporaryDirectory
            from pathlib import Path
            with TemporaryDirectory() as d:
                path=Path(d)/'source.parquet'
                con.register('src',pd.DataFrame(fields));con.execute('COPY src TO ? (FORMAT PARQUET)',[str(path)])
                frozen=path.read_bytes()
                e,log=exposure_events(con,path,[case],[current])
                amended=paper('2021-06-03','110.00','restated_close')|dict(pdf_sha256='b'*64)
                later,_=exposure_events(con,path,[case],[current,amended])
                columns=['day','report_period','profit_new','cash_new','profit_new_sources','cash_new_sources']
                pd.testing.assert_frame_equal(e.loc[e.day<date(2021,6,3),columns].reset_index(drop=True),
                    later.loc[later.day<date(2021,6,3),columns].reset_index(drop=True))
                self.assertAlmostEqual(later.loc[later.day==date(2021,6,3),'profit_new'].item(),16/95)
                self.assertEqual(frozen,path.read_bytes())
        e=e.set_index('day')
        for d in ('2021-03-01','2021-04-01'):
            r=e.loc[date.fromisoformat(d)];self.assertTrue(r.b_selected and r.profit_used_bad)
            self.assertAlmostEqual(r.profit_old,.16);self.assertAlmostEqual(r.profit_new,16/90)
        self.assertFalse(e.loc[date(2021,8,1)].b_selected)
        self.assertEqual(e.loc[date(2021,8,1)].profit_new,e.loc[date(2021,8,1)].profit_old)
        self.assertEqual(apply_age(1.,'valid',184),(None,'stale_report'))
        self.assertEqual(apply_age(None,'unverified_scope',184),(None,'unverified_scope'))

    def test_document_cannot_override_an_unrelated_hold(self):
        f=paper();row=[None]*15
        row[4],row[7],row[10]=120.,True,True
        self.assertTrue(apply_document(row,'documented_period_close_unresolved',True,f))
        for pos in (6,8):
            row[pos]=True
            self.assertFalse(apply_document(row,(120,{}),True,f));row[pos]=False
        self.assertFalse(apply_document(row,'unverified_statement_scope_or_unit',True,f))
        self.assertFalse(apply_document(row,(120,{}),False,f))

    def test_rank_membership_separate_from_common_values_with_ties(self):
        with duckdb.connect() as con:
            con.execute('CREATE TABLE paired AS SELECT 1 AS trade_date,x::DOUBLE AS cash_old,y::DOUBLE AS cash_new '
                        'FROM (VALUES(1,1),(3,2),(3,4),(NULL,0),(NULL,NULL)) t(x,y)')
            r=rank_effect(con,'cash')
            self.assertEqual(r['pairs'],3)
            self.assertEqual(r['common_rank_changed'],2)
            self.assertEqual(r['membership_rank_effect'],3)

    def test_missing_company_cannot_be_removed_or_replaced_with_other_keys(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp, duckdb.connect() as con:
            files=[]
            for sid in ('X','Y'):
                file=Path(tmp)/(sid+'.parquet')
                # COPY 的目标参数可能先于 SELECT 参数绑定；单独绑定查询，再明确写入临时路径。
                con.sql("SELECT ? AS security_id,'S' AS stock_code, DATE '2020-01-01' AS trade_date,"+
                    "TIMESTAMP '2020-01-01 15:01:00' AS feature_available_at,TIMESTAMP '2020-01-02' AS earliest_decision_at,"+
                    "false AS price_volume_valid,'train' AS stage,NULL::DOUBLE AS supplier_profit",
                    params=[sid]).write_parquet(str(file))
                self.assertTrue(file.is_file())
                self.assertEqual(con.read_parquet(str(file)).project('security_id').fetchall()[0][0], sid)
                files.append(str(file))
            a={'months':{str(p):files[0] for p in pd.period_range('2021-01',periods=70,freq='M')}}
            b={'months':a['months']|{'2021-01':files[1]}}
            with self.assertRaisesRegex(ValueError,'candidate key'):
                identical_keys(con,SimpleNamespace(file=lambda x:x),a,b)

    def test_unknown_schema_or_unbound_experiment_refused(self):
        with self.assertRaises(ValueError):
            cutoff_decision([dict(task={'method':'get_fina_reports'},rows=1,columns=['bs_total_assets','new_origin'])],
                            [],[],{'status':'passed'})
        from quant_core.financial_repair_experiment import run_release
        with patch('quant_core.financial_repair_experiment.verify_release',side_effect=ValueError('unbound release')), \
             patch('quant_core.experiment_runner.run_one') as training:
            with self.assertRaises(ValueError): run_release(object())
            training.assert_not_called()
