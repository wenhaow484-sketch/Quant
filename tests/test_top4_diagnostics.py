import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import duckdb
import numpy as np
import pandas as pd

from quant_core.frozen_source import verify_git_source
from quant_core.lake import parquet_new
from quant_core.top4_diagnostics import prepare_factors


class Top4DiagnosticsTests(unittest.TestCase):
    def test_immutable_code_bytes_must_match_the_recorded_digest(self):
        old, active = b'frozen code\n', b'new code\n'
        digest = hashlib.sha256(old).hexdigest()
        with TemporaryDirectory() as tmp, patch('quant_core.frozen_source.subprocess.run') as git:
            path = Path(tmp)/'src'/'quant_core'/'example.py'
            path.parent.mkdir(parents=True)
            path.write_bytes(active)
            git.return_value = SimpleNamespace(stdout=old)
            result = verify_git_source({'example.py':digest}, 'commit', {'example.py'}, repo=tmp)
            self.assertNotEqual(result['example.py']['active_sha256'], digest)
            git.assert_called_once()
            git.return_value = SimpleNamespace(stdout=active)
            with self.assertRaisesRegex(ValueError, 'Git冻结源码'):
                verify_git_source({'example.py':digest}, 'commit', {'example.py'}, repo=tmp)

    def test_factors_use_consecutive_market_days_and_verified_identity(self):
        days = pd.bdate_range('2025-01-01', periods=26)
        keys = pd.DataFrame({'stock_code': ['old']*10+['new']*16, 'trade_date':days})
        plain = keys.assign(trade_status_native=0, units_verified=True, amount_cny=[10.]*20+[20.]*6)
        close = keys.assign(close_post=np.arange(100.,126.))
        status = keys.assign(is_suspended=False)
        identity = keys.assign(security_id='verified')
        with TemporaryDirectory() as tmp:
            sources = {}
            for name, frame in {'daily_prices':plain, 'adjusted_close':close, 'status_daily':status,
                                'mart':identity}.items():
                path = Path(tmp)/(name+'.parquet')
                parquet_new(frame,path)
                sources[name] = [str(path)]
            with duckdb.connect() as con:
                prepare_factors(con,sources,days)
                (amount, vol), = con.execute('SELECT amount_ratio,realized_vol FROM factors WHERE trade_date=?',
                                              [days[24]]).fetchall()
                self.assertAlmostEqual(amount,np.log(2))
                self.assertAlmostEqual(vol,np.std(np.arange(105.,125.)/np.arange(104.,124.)-1,ddof=1)*np.sqrt(252))
            status.loc[7,'is_suspended'] = True
            path = Path(tmp)/'suspended.parquet'
            parquet_new(status,path)
            sources['status_daily'] = [str(path)]
            with duckdb.connect() as con:
                prepare_factors(con,sources,days)
                self.assertEqual(con.execute('SELECT amount_ratio,realized_vol FROM factors WHERE trade_date=?',
                                             [days[24]]).fetchall(),[(None,None)])
