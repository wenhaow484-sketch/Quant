"""七只股票、2023年5—7月及六月名单的有界授权域；不放开原适配器。"""
import time

from .bulk_tasks import PILOT_SYMBOLS
from .interface_probe import PandaDataProbeProvider
from .lake import request_key
from .provider import ProviderError


def validate_pilot_scope(method, params):
    request_key(method,params)
    if method=='get_trade_list':
        dates=params.get('date',[]);dates=[dates] if isinstance(dates,str) else dates
        if not dates or len(dates)>3 or len(set(dates))!=len(dates) or params.get('exchange')!='SH' or any(not '20230601'<=d<='20230630' for d in dates):
            raise ProviderError('outside_pilot_scope')
        return
    if method not in ('get_stock_daily','get_stock_daily_post','get_suspended_list','get_st_list'):
        raise ProviderError('outside_pilot_scope')
    start,end=params.get('start_date',''),params.get('end_date','')
    if not '20230501'<=start<=end<='20230731':raise ProviderError('outside_pilot_scope')
    symbols=params.get('symbol');symbols=[symbols] if isinstance(symbols,str) else symbols
    if not symbols:
        if method!='get_suspended_list' or params.get('is_suspended') is not True or not '20230601'<=start<=end<='20230630':
            raise ProviderError('outside_pilot_scope')
    elif len(symbols)>7 or len(set(symbols))!=len(symbols) or not set(symbols).issubset(PILOT_SYMBOLS):
        raise ProviderError('outside_pilot_scope')
    if method in ('get_stock_daily','get_stock_daily_post') and (params.get('st') is not True or params.get('indicator')!=''):
        raise ProviderError('filtered_sample_not_allowed')


class BulkPilotProvider(PandaDataProbeProvider):
    def __init__(self, settings, tasks, *, allow_http=False, remaining=30):
        for task in tasks:validate_pilot_scope(task['method'],task['params'])
        super().__init__(settings,allow_http=allow_http)
        self.max_calls=max(1,min(remaining,30))
        self.timeout=35
        self._approved={request_key(t['method'],t['params']) for t in tasks}
        self._last=0.

    def __enter__(self):
        super().__enter__();self.meta['scope']='bulk_pilot_202306_v1';return self

    def fetch(self,method,params):
        validate_pilot_scope(method,params)
        time.sleep(max(0.,1.-(time.monotonic()-self._last)))
        try:return super().fetch(method,params)
        finally:self._last=time.monotonic()
