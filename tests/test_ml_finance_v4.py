from datetime import date,timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import duckdb
import pandas as pd

from quant_core.ml_finance_history import chain,label_matches
from quant_core.ml_finance_data import load_month
from quant_core.ml_finance_panel import calculate,FEATURE_NAMES
from quant_core.ml_finance_periods import public_roa_pair,ttm_sql
from quant_core.ml_finance_plan import FACTORS,qend
from quant_core.ml_finance_results import aggregate,STAGES,TRANSITIONS


class VersionTests(unittest.TestCase):
    def test_clean_field_name_and_scope(self):
        self.assertTrue(label_matches('parent_profit','1.归属于母公司股东的净利润（净亏损以“－”号填列）'))
        self.assertTrue(label_matches('revenue','其中：营业收入'))
        self.assertFalse(label_matches('revenue','营业总收入'))
        self.assertFalse(label_matches('parent_profit','扣除非经常性损益后的归母净利润'))
        self.assertFalse(label_matches('profit','归属于普通股的净利润'))

    def test_closed_chain_collapses_only_identical_same_day_events(self):
        first=date(2023,4,1);next_day=date(2024,3,5);last=date(2024,4,20)
        a=(next_day,Decimal('-10'),Decimal('0'),True);b=(last,Decimal('0'),Decimal('8'),True)
        self.assertEqual(chain(first,8,[next_day,last],[a,a,b]),[(first,-10),(next_day,0),(last,8)])
        self.assertFalse(chain(first,8,[next_day,last],[a,(next_day,-10,2,True),b]))
        self.assertFalse(chain(first,7,[last],[a,b]))
        self.assertFalse(chain(first,8,[date(2024,1,3),last],[a,b]))
        self.assertFalse(chain(first,8,[last],[(last,0,8,False)]))

    def test_four_contiguous_quarters_and_year_end(self):
        with duckdb.connect() as con:
            std,q=ttm_sql('p')
            def compute(period,vals):
                cur=con.execute('SELECT '+std+','+','.join(q)+' FROM (VALUES (?::DATE,?,?,?,?,?,?)) '
                                'm(period,p0,p1,p2,p3,p4,p_fy)',[period,*vals]).fetchall()[0]
                return cur
            self.assertEqual(compute('2023-06-30',[-4,3,9,8,4,9]),(1,-7,3,1,4))
            self.assertIsNone(compute('2023-06-30',[-4,None,9,8,4,9])[1])
            self.assertEqual(compute('2023-12-31',[-5,None,None,None,None,None])[0],-5)
            self.assertEqual(con.sql("SELECT "+qend("DATE '2024-06-30'",1)).fetchall()[0][0],date(2024,3,31))

    def test_mean_does_not_mix_scopes_units_or_revision_dates(self):
        day=date(2024,5,1)
        a=dict(security_id='X',period=date(2023,12,31),public_day=day-timedelta(days=3),source='issuer',
               version='A',supersedes=None,unit='decimal',scope='consolidated',basis='ttm_mean_corresponding_closes',
               currency='CNY',complete=True,value=-0.04)
        b=dict(a,version='B',source='journal',value=0.02)
        self.assertEqual(public_roa_pair([a,b],day)[:2],(-0.01,'two_published_roas'))
        for override in [dict(public_day=day),dict(scope='parent'),dict(unit='percent'),dict(basis='single_quarter'),
                         dict(source='issuer'),dict(currency='USD'),dict(complete=False),dict(value=float('inf'))]:
            self.assertIsNone(public_roa_pair([a,dict(b,**override)],day))
        revised=dict(a,version='A2',public_day=day,supersedes='A',value=0.05)
        self.assertIsNone(public_roa_pair([a,revised],day))
        self.assertEqual(public_roa_pair([a,revised],day+timedelta(days=1))[:2],(0.05,'ordered_revision'))


def table(con,name,types,rows):
    con.execute('CREATE TABLE '+name+'('+','.join(col+' '+dtype for col,dtype in types.items())+')')
    if rows:
        con.executemany('INSERT INTO '+name+' VALUES ('+','.join('?' for col in types)+')',
                       [[row.get(col) for col in types] for row in rows])


def D(text):
    return date.fromisoformat(text)


def base(**values):
    row=dict(security_id='X',stock_code='X',trade_date=D('2023-11-01'),file_row_number=0,price_volume_valid=True,
             stage='frozen',report_period=D('2023-09-30'),report_age_days=32,first_disclosure=D('2023-10-22'),
             kind='general_only',tick=D('2023-10-23'),on_time=True,direct_cap=100.,verified_book=-15.,
             total_a_shares=7.,total_shares=20.,preferred_shares=0.,preferred_flag=False,stated_preferred=False)
    return dict(row,**values)


def period(end,disclosed,tick,**values):
    row=dict(security_id='X',kind='general_only',period=D(end),tick=D(tick),disclosed=D(disclosed),
             through_day=D(end)+timedelta(days=250),max_component_pub=D(disclosed))
    return dict(row,**values)


def panel(rows,periods=(),pairs=()):
    ftypes={'security_id':'VARCHAR','stock_code':'VARCHAR','trade_date':'DATE','file_row_number':'BIGINT',
            'price_volume_valid':'BOOLEAN','stage':'VARCHAR','feature_available_at':'TIMESTAMPTZ','report_period':'DATE',
            'report_age_days':'INTEGER','first_disclosure':'DATE','kind':'VARCHAR','tick':'DATE','on_time':'BOOLEAN',
            'cap_batch':'VARCHAR','retrieved_at':'TIMESTAMPTZ','preferred_flag':'BOOLEAN','stated_preferred':'BOOLEAN'}
    nums=('direct_cap verified_book market_a market_common total_a_shares total_shares preferred_shares parent_ttm_known '
          'net_ttm equity parent_equity equity_py previous_parent_equity asset old_assets asset_py debt old_debt cfo_basis '
          'loss_basis revenue_current revenue_previous').split()
    ftypes.update(dict.fromkeys([*nums,*FACTORS],'DOUBLE'))
    ftypes.update(dict.fromkeys(['direct_reason','book_reason',*[f+'_reason' for f in FACTORS[3:]]],'VARCHAR'))
    days=('period tick disclosed through_day max_component_pub revised_parent revised_net revised_equity revised_equity_py '
          'revised_assets revised_assets_py revised_ocf revised_net0 revised_income revised_income_py revised_liabilities').split()
    money='parent_ttm net_ttm equity equity_py assets assets_py income income_py net0 ocf liabilities parent_four net_four roe roa'.split()
    stypes={**dict.fromkeys(['security_id','kind','parent_route','net_route'],'VARCHAR'),**dict.fromkeys(days,'DATE'),
            **dict.fromkeys(money,'DOUBLE')}
    ptypes={'security_id':'VARCHAR','period':'DATE','pub':'DATE','value':'DOUBLE','route':'VARCHAR',
            'source_a':'VARCHAR','source_b':'VARCHAR','value_a':'DOUBLE','value_b':'DOUBLE'}
    with duckdb.connect() as con:
        table(con,'frozen',ftypes,rows);table(con,'series',stypes,list(periods));table(con,'pairs',ptypes,list(pairs))
        calculate(con)
        return con.sql('FROM result ORDER BY trade_date,original_ordinal').df()


class PanelTests(unittest.TestCase):
    def test_month_reader_keeps_nan_and_requires_explicit_fallback(self):
        with TemporaryDirectory() as tmp,duckdb.connect() as con:
            folder=Path(tmp)
            keys="SELECT sym security_id,sym stock_code,DATE '2024-04-01' trade_date,sym='B' price_volume_valid FROM (VALUES ('B'),('A')) v(sym)"
            con.execute('CREATE TEMP TABLE keys AS '+keys)
            columns=','.join('NULL::DOUBLE AS '+col for col in FEATURE_NAMES.values())
            con.execute(f'COPY (SELECT *,{columns},NULL::BOOLEAN loss_flag FROM keys) TO ? (FORMAT PARQUET)',[str(folder/'main.parquet')])
            con.execute("COPY (SELECT * EXCLUDE(price_volume_valid),0.1 AS ep_with_fallback FROM keys) TO ? (FORMAT PARQUET)",
                        [str(folder/'optional.parquet')])
            refs={'model_features':{'path':'main.parquet','sha256':'main'},
                  'ttm_fallbacks':{'path':'optional.parquet','sha256':'optional'}}
            data={'panel':{'months':{'2024-04':'month'}},'month':{'outputs':refs,'statistics':{'rows':2,'price_volume':1}}}
            reader=SimpleNamespace(json=lambda ref:data[ref['path'] if isinstance(ref,dict) else ref],file=lambda ref:folder/ref['path'])
            with patch('quant_core.ml_finance_data.FrozenReader',return_value=reader),patch('quant_core.ml_finance_data.read',
                    return_value={'version':'synthetic','panel':{'path':'panel','sha256':'a'*64}}):
                with self.assertRaises(TypeError):
                    load_month('2024-04',settings=object())
                all_rows=load_month('2024-04',version='v4',settings=object())
                self.assertEqual(all_rows.attrs['release_sha256'],'a'*64)
                self.assertEqual(list(all_rows.stock_code),['A','B'])
                self.assertNotIn('ep_with_fallback',all_rows)
                opt=load_month('2024-04',version='v4',settings=object(),price_volume_only=True,include_fallback=True)
                self.assertEqual(list(opt.stock_code),['B'])
                self.assertTrue(pd.isna(opt.parent_earnings_yield_ttm.iloc[0]))
                self.assertAlmostEqual(opt.ep_with_fallback.iloc[0],0.1)
                self.assertEqual(opt.attrs['fallback_sha256'],'optional')
                with self.assertRaisesRegex(ValueError,'outside'):
                    load_month('2030-01',version='v4',settings=object())

    def test_cap_only_gate_signed_zero_and_missing(self):
        rows=[base(file_row_number=i,direct_cap=cap,verified_book=book,parent_ttm_known=profit)
              for i,(cap,book,profit) in enumerate([(100,-15,-8),(100,0,0),(0,2,2),(-1,2,2),
                                                     (float('inf'),2,2),(None,2,2),(100,None,None)])]
        f=panel(rows)
        self.assertAlmostEqual(f.loc[0,'size'],4.605170185988092)
        self.assertEqual((f.loc[0,'share_scope_note'],f.loc[0,'bp'],f.loc[0,'ep']),('mixed_share_classes',-0.15,-0.08))
        self.assertEqual((f.loc[1,'bp'],f.loc[1,'ep']),(0,0))
        self.assertEqual(f.loc[2,'vendor_market_cap_cny'],0)
        self.assertTrue(f.loc[2:5,['size','bp','ep']].isna().all().all())
        self.assertTrue(pd.isna(f.loc[6,'ep']) and pd.isna(f.loc[6,'bp']))

    def test_current_amounts_shared_between_ep_roe_roa_and_cash(self):
        now=period('2023-09-30','2023-10-22','2023-10-23',parent_ttm=-15,net_ttm=-10,equity=60,equity_py=40,
                   assets=110,assets_py=90,net0=-5,ocf=4,liabilities=130,income=12,income_py=0)
        r=panel([base()],[now]).iloc[0]
        self.assertEqual((r.ep,r.parent_roe_ttm,r.roa_ttm,r.cash_profit),(-0.15,-0.3,-0.1,0.8))
        self.assertTrue(r.loss_flag)
        self.assertGreater(r.leverage,1)
        self.assertTrue(pd.isna(r.revenue_yoy))
        self.assertEqual(r.revenue_change_cny,12)
        self.assertTrue(pd.isna(r.ep_back_value))

    def test_fallback_recomputes_both_endpoints_and_keeps_current_nan(self):
        latest=period('2023-09-30','2023-10-22','2023-10-23',equity=900,assets=1000)
        middle=period('2023-06-30','2023-08-21','2023-10-23',parent_ttm=24,net_ttm=-8,equity=60,equity_py=100,
                      assets=160,assets_py=240,roe=0.3,roa=-0.04)
        earlier=period('2023-03-31','2023-04-21','2023-10-23',parent_ttm=12,roe=0.1,roa=0.1)
        r=panel([base()],[latest,middle,earlier]).iloc[0]
        self.assertTrue(pd.isna(r.ep) and pd.isna(r.roa_ttm))
        self.assertEqual((r.ep_back_value,r.parent_roe_ttm_back_value,r.roa_ttm_back_value),(0.24,0.3,-0.04))
        self.assertEqual(r.ep_offset,1)
        self.assertEqual(r.ep_back_period.date(),D('2023-06-30'))
        r=panel([base(equity=-1)],[latest,middle]).iloc[0]
        self.assertTrue(pd.isna(r.parent_roe_ttm_back_value))

    def test_250_inclusive_and_series_expiry(self):
        end=D('2023-03-31')
        older=period('2023-03-31','2023-04-21','2023-11-01',parent_ttm=10)
        mid=period('2023-06-30','2023-08-21','2023-10-23',parent_ttm=7,through_day=D('2023-10-31'))
        rows=[base(trade_date=end+timedelta(days=i),report_age_days=(end+timedelta(days=i)-D('2023-09-30')).days) for i in (250,251)]
        f=panel(rows,[older,mid])
        self.assertEqual(f.loc[0,'ep_back_value'],0.1)
        self.assertEqual(f.loc[0,'ep_offset'],2)
        self.assertTrue(pd.isna(f.loc[1,'ep_back_value']))

    def test_ordered_revision_available_next_day_only(self):
        rows=[base(trade_date=D(d),parent_ttm_known=10) for d in ('2023-10-30','2023-10-31')]
        latest=period('2023-09-30','2023-10-22','2023-10-23',parent_ttm=10)
        corrected=dict(latest,tick=D('2023-10-31'),revised_parent=D('2023-10-30'),parent_ttm=14)
        f=panel(rows,[latest,corrected])
        self.assertEqual(list(f.ep),[0.1,0.14])

    def test_roa_complete_published_pair_is_secondary(self):
        pair=dict(security_id='X',period=D('2023-09-30'),pub=D('2023-10-30'),value=0.015,route='two_published_roas',
                  source_a='one',value_a=0.01,source_b='two',value_b=0.02)
        rows=[base(trade_date=D(d)) for d in ('2023-10-30','2023-10-31')]
        f=panel(rows,pairs=[pair])
        self.assertTrue(pd.isna(f.loc[0,'roa_ttm']))
        self.assertEqual(f.loc[1,'roa_ttm'],0.015)
        self.assertEqual(f.loc[1,'roa_source_difference'],-0.01)
        row=base(net_ttm=12,asset=100,asset_py=100)
        self.assertEqual(panel([row],pairs=[pair]).iloc[0].roa_ttm,0.12)

    def test_stage_accounting_zero_pool(self):
        base_row={'pool':'all','denominator':120,'v3':3,'formula':100,'history':102,'current':102,'optional':104}
        for b,a,k in TRANSITIONS:
            base_row[k+'_added']=base_row[a]-base_row[b]
            base_row[k+'_exited']=0
        empty=dict.fromkeys(base_row,0)|{'pool':'empty'}
        r=aggregate(pd.DataFrame([base_row,empty]),['pool']).set_index('pool')
        self.assertEqual(r.loc['all','formula_added'],97)
        self.assertEqual(r.loc['all','history_added'],2)
        self.assertEqual(r.loc['all','fallback_added'],2)
        self.assertEqual(r.loc['all','current_days100'],1)
        self.assertTrue(pd.isna(r.loc['empty','current_rate']))
