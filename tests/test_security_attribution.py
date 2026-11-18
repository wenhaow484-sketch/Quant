import unittest

import numpy as np
import pandas as pd

from quant_core.security_attribution import blocked_quotes, pair_days, stock_days


class SecurityAttributionTests(unittest.TestCase):
    def setUp(self):
        self.days=pd.date_range('2026-06-30',periods=3)

    def book(self, other=False):
        d=self.days
        if other:
            # The control buys at the same opening at which the model sells.
            fills=[(1,'buy',120.,12.),(2,'sell',150.,15.)]
            marks=[(1,140.,12.,120.)]
            cash=[1000,879,1028]
            equity=[1000,1019,1028]
        else:
            fills=[(0,'buy',100.,10.),(1,'sell',120.,12.)]
            marks=[(0,110.,10.,100.)]
            cash=[899,1018,1018]
            equity=[1009,1018,1018]
        orders=pd.DataFrame([dict(phase=0,date=d[i],security_id='stable',stock_code='old.SZ' if i==0 else 'new.SZ',
                        side=side,status='simulated',gross=g,post_open=px,fee=1.,slippage=0.) for i,side,g,px in fills])
        positions=pd.DataFrame([dict(phase=0,date=d[i],security_id='stable',stock_code='old.SZ' if i==0 else 'new.SZ',
                        value=v,entry_post=px,entry_basis=b) for i,v,px,b in marks])
        nav=pd.DataFrame(dict(phase=0,date=d,cash=cash,equity=equity,costs=[int(i in [f[0] for f in fills]) for i in range(3)]))
        return nav,orders,positions

    def test_opposite_open_trades_are_distinct_exposures_and_balance(self):
        x=stock_days(*self.book(),1000)
        h=stock_days(*self.book(True),1000)
        paired,daily=pair_days({'XGBoost':x,'IdentityHash':h})
        self.assertTrue(paired.common.eq(0).all())
        middle=daily.iloc[1]
        self.assertAlmostEqual(middle.xgb_only,10/1009)
        self.assertAlmostEqual(middle.hash_only,-20/1000)
        self.assertAlmostEqual(middle.net,1018/1009-1019/1000)
        same,_=pair_days({'XGBoost':x,'IdentityHash':x})
        self.assertTrue(same.net.eq(0).all())
        self.assertEqual(x[2]['pnl'],0)

    def test_cash_only_and_a_broken_close(self):
        nav,orders,holds=self.book()
        flat=nav.assign(equity=1000.,cash=1000.,costs=0.)
        cash=stock_days(flat,orders.iloc[:0],holds.iloc[:0],1000)
        paired,daily=pair_days({'XGBoost':cash,'IdentityHash':cash})
        self.assertTrue(paired.empty)
        self.assertEqual(len(daily),3)
        self.assertTrue(daily.net.eq(0).all())
        nav['equity']=nav.equity.astype(float)
        nav.loc[0,'equity']+=.02
        with self.assertRaisesRegex(ValueError,'balance'):
            stock_days(nav,orders,holds,1000)

    def test_blocked_quote_never_enters_account_or_uses_immature_label(self):
        nav,orders,held=self.book()
        s,e,m=self.days
        blocked=orders.iloc[[0]].assign(signal_date=s,date=e,due_date=m,status='buy_cap',units=10.,
                                         ordinary_open=11.,gross=np.nan,fee=0.,slippage=0.)
        quotes=pd.DataFrame([dict(security_id='stable',stock_code='old.SZ',signal_date=s,entry=e,realized=m,
                       valid=True,quote_return=.1,available=m.tz_localize('Asia/Shanghai')+pd.Timedelta(hours=15))])
        held=held.iloc[:0].assign(entry_date=s,stale=False)
        result=blocked_quotes(blocked,held,quotes,m)
        self.assertAlmostEqual(result.quoted_buy_pnl.iloc[0],11.)
        self.assertTrue(blocked_quotes(blocked,held,quotes,e).quoted_buy_pnl.isna().all())
        self.assertTrue(blocked_quotes(blocked.assign(status='slot_occupied'),held,quotes,m).quoted_buy_pnl.isna().all())
