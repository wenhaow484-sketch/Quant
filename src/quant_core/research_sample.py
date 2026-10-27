"""沪深研究小样本的有限采集入口；授权不能由旧任务或配置继承。"""
from .interface_probe import PandaDataProbeProvider, probe_settings
from .lake import Lake, request_key


def research_requests():
    requests = []
    for symbol, end in [('000001.SZ', '20230613'), ('000001.SZ', '20230712'), ('002411.SZ', '20230712')]:
        requests.append({'method': 'get_stock_daily_post', 'params': {
            'symbol': symbol, 'start_date': '20230301', 'end_date': end,
            'fields': [], 'indicator': '', 'st': True}})
    for method in ('get_suspended_list', 'get_st_list'):
        requests.append({'method': method, 'params': {
            'symbol': ['000001.SZ', '002411.SZ'], 'start_date': '20230301', 'end_date': '20230712'}})
    return requests


class ResearchSampleProvider(PandaDataProbeProvider):
    """同样的内存认证及 TLS 保护，仅允许本轮公开的五项请求。"""

    def __init__(self, settings, allow_http=False):
        super().__init__(settings, allow_http=allow_http)
        self.max_calls = len(research_requests())
        self._approved = {request_key(p['method'], p['params']) for p in research_requests()}

    def __enter__(self):
        super().__enter__()
        self.meta['scope'] = 'sh_sz_research_sample_v1'
        return self


def collect_research_sample(settings, *, allow_http=False):
    """只补缺失 Raw，不 refresh；与主 catalog 分离。"""
    from contextlib import ExitStack
    results = []
    with Lake(probe_settings(settings)) as lake, lake.writer(), ExitStack() as stack:
        provider = None
        for item in research_requests():
            method, params = item['method'], item['params']
            record = lake.cached(method, params)
            reused = record is not None
            if record is None:
                if provider is None:
                    provider = stack.enter_context(ResearchSampleProvider(settings, allow_http=allow_http))
                frame = provider.fetch(method, params)
                record = lake.save_raw(method, params, frame, provider.meta, provider.sensitive_values)
            frame, meta = lake.read_raw(record)
            results.append({'method': method, 'params': params, 'rows': len(frame),
                            'batch_id': record['batch_id'], 'reused': reused})
    return results
