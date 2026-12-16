"""按冻结月清单构建指数及股本/市值参照，独立发布，不替换旧Core。"""
import json
from pathlib import Path
import os
import subprocess
import time

import duckdb
import numpy as np
import pandas as pd

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT, within_root
from .frozen_inputs import frozen_history_inputs
from .infra.artifacts import json_new, utc_now
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .infra.artifacts import file_reference
from .reference_data import collect
from .reference_quality import read_raw, equal_split, index_prices, share_capital, check_keys
from .replay_inputs import FrozenReader


def load_reference_plan(path):
    value = json.loads(Path(path).read_text(encoding='utf-8'))
    required = {'schema_version', 'name', 'start', 'end', 'inputs', 'audit_collections',
        'index_symbols', 'share_batch_size', 'share_use', 'industry_use', 'output_namespace'}
    if set(value) != required or type(value['schema_version']) is not int or value['schema_version'] != 1:
        raise ValueError('参考方案字段/schema不符')
    if value['share_use'] != 'retrospective_exposure_only' or value['industry_use'] != 'quarantine_until_historical_intervals_verified':
        raise ValueError('尚未支持的用途')
    if value['output_namespace'] != 'research_reference_v1':
        raise ValueError('未知输出命名空间')
    if type(value['share_batch_size']) is not int or not 1 <= value['share_batch_size'] <= 1000:
        raise ValueError('批量参数超出审核范围')
    if value['index_symbols'] != ['000300.SH', '000905.SH', '000852.SH']:
        raise ValueError('指数代码/价格指数口径需要先核验')
    if set(value['inputs']) != {'baseline', 'acceptance'}:
        raise ValueError('缺少明确冻结来源')
    for ref in [*value['inputs'].values(), *value['audit_collections']]:
        if set(ref) != {'path', 'sha256'} or len(ref['sha256']) != 64:
            raise ValueError('来源引用格式错误')
    if not isinstance(value['name'], str) or not value['name']:
        raise ValueError('缺少方案名称')
    from datetime import date
    if date.fromisoformat(value['start']) > date.fromisoformat(value['end']):
        raise ValueError('起止日倒置')
    return value


class ReferenceInputs:
    def __init__(self, settings, plan):
        self.settings, self.plan = settings, plan
        self.reader = FrozenReader(settings)
        self.baseline = self.reader.json(plan['inputs']['baseline'])
        if self.baseline['acceptance'] != plan['inputs']['acceptance']:
            raise ValueError('Mart与历史验收来源冲突')
        self.history, self.periods, _, self.calendar, self.calendar_snapshot = frozen_history_inputs(settings, plan['inputs']['acceptance'])
        self.reader.json(plan['inputs']['acceptance'])
        for ref in self.calendar_snapshot['quality_references']:
            self.reader.json(ref)
        for ref in self.calendar_snapshot['calendar_references']:
            self.reader.calendar(ref)
        if not self.periods[0] <= plan['start'][:7] <= plan['end'][:7] <= self.periods[-1]:
            raise ValueError('日期超出冻结历史范围')
        self.periods = [p for p in self.periods if plan['start'][:7] <= p <= plan['end'][:7]]
        self.mart_refs = {Path(r['path']).stem: r for r in self.baseline['partitions']}

    def month(self, period, *, audit=False):
        manifest = self.reader.json(self.mart_refs[period])
        if manifest['acceptance'] != self.plan['inputs']['acceptance'] or manifest['period'] != period:
            raise ValueError('冻结Mart月来源冲突')
        mart = self.reader.file(manifest['partition'])
        price = self.reader.partition(self.history['monthly'][period]['base_core'], 'daily_prices')
        # 资格样本使用其明确月份，不被待构建子区间裁掉；仍来自同一冻结来源。
        start = str(pd.Period(period).start_time.date()) if audit else self.plan['start']
        end = str(pd.Period(period).end_time.date()) if audit else self.plan['end']
        with duckdb.connect(config={'threads': 2, 'memory_limit': '768MB'}) as con:
            anchor = con.execute('SELECT security_id,stock_code,trade_date FROM read_parquet(?) WHERE trade_date BETWEEN ? AND ? ORDER BY trade_date,stock_code',
                [str(mart), start, end]).df()
            prices = con.execute('SELECT stock_code,trade_date,close FROM read_parquet(?) WHERE trade_date BETWEEN ? AND ?',
                [str(price), start, end]).df()
        check_keys(anchor, ['security_id', 'trade_date'])
        return anchor, prices


def qualification(bundle):
    """真实拆分、日历和公司行动证据。单位样本证明不外推为全市场PIT。"""
    items = {}
    for ref in bundle.plan['audit_collections']:
        report = bundle.reader.json(ref)
        if report['kind'] != 'research_reference_collection_v1':
            raise ValueError('不是接口调查清单')
        for item in report['results']:
            if item.get('record'):
                items[item['task']['id']] = item
    def frame(key):
        return read_raw(bundle.reader, items[key]['record'])[0]
    index_full = frame('index_2021-01-01_2021-12-31')
    index_check = equal_split(index_full, [frame('index_2021-01-01_2021-06-30'), frame('index_2021-07-01_2021-12-31')], ['symbol', 'date'])
    index_prices(index_full, bundle.plan['index_symbols'], bundle.calendar, '2021-01-01', '2021-12-31')
    shares_check = equal_split(frame('shares_split_2023-06-01_2023-06-30'),
        [frame('shares_split_2023-06-01_2023-06-15'), frame('shares_split_2023-06-16_2023-06-30')], ['symbol', 'date'])
    capacity_check = equal_split(frame('capacity_1000'),
        [frame('capacity_first_500'), frame('capacity_last_500')], ['symbol', 'date'])
    change = frame('shares_corporate_action').set_index('date')
    ratio = float(change.loc['20230426', 'total'] / change.loc['20230425', 'total'])
    if abs(ratio - 1.8) > 1e-8:
        raise ValueError('股本除权生效样本与发行人公告不符')
    anchor, price = bundle.month('2023-06', audit=True)
    raw = frame('shares_2023-06-01')
    cap = share_capital(raw, anchor, price)
    factor = frame('factor_market_cap').rename(columns={'symbol': 'stock_code'})
    factor['trade_date'] = pd.to_datetime(factor.pop('date'), format='%Y%m%d')
    paired = factor.merge(cap[['stock_code', 'trade_date', 'total_cap_a_quote_cny']], on=['stock_code','trade_date'], validate='one_to_one')
    relative = (paired.market_cap/paired.total_cap_a_quote_cny-1).abs()
    if len(paired) != 80 or relative.isna().any() or relative.max() > 1e-8:
        raise ValueError('同日未复权价格×股本与供方市值样本不符')
    return dict(index_calendar='PASS', index_split=index_check, share_split=shares_check, capacity_split=capacity_check,
        share_units='shares', cap_units='CNY', corporate_action_ratio=ratio,
        independent_evidence='https://www.catl.com/uploads/1/file/public/202310/20231026094923_07l8p5pisi.pdf',
        same_supplier_cap_check=dict(rows=len(paired), max_relative_error=float(relative.max()), independent=False),
        share_admission='retrospective_exposure_only', pit_verified=False,
        industry_admission='UNVERIFIED: classification version/availability evidence incomplete',
        audit_sources=bundle.plan['audit_collections'])


def history_tasks(bundle):
    tasks = []
    for period in bundle.periods:
        days = bundle.calendar[(bundle.calendar.strftime('%Y-%m') == period) &
            (bundle.calendar >= bundle.plan['start']) & (bundle.calendar <= bundle.plan['end'])]
        if not len(days):
            continue
        start, end = days[0].strftime('%Y-%m-%d'), days[-1].strftime('%Y-%m-%d')
        tasks.append(dict(id='index_'+period, method='get_index_daily', params=dict(
            symbol=bundle.plan['index_symbols'], start_date=start, end_date=end, fields=['symbol','date','open','close','high','low','pre_close'])))
        anchor, _ = bundle.month(period)
        codes = sorted(anchor.stock_code.unique())
        size = bundle.plan['share_batch_size']
        for offset in range(0, len(codes), size):
            tasks.append(dict(id=f'shares_{period}_{offset//size:03d}', method='get_share_float', params=dict(
                symbol=codes[offset:offset+size], start_date=start, end_date=end,
                fields=['symbol','date','total','total_a','circulation_a','free_circulation','non_circulation_a','preferred_shares'])))
    return tasks


def build_reference(settings, plan_path, *, write=False, allow_http=True, peak_memory=lambda: None, progress=print):
    plan = load_reference_plan(plan_path)
    digest = fingerprint(plan)
    root = settings.core/'research_reference_v1'/digest
    if write and (root/'manifest.json').exists():
        ref = file_reference(settings, root/'manifest.json')
        report = read_reference(settings, ref)
        if report['plan'] != plan:
            raise ValueError('已发布版本与所选方案不符')
        return dict(reference=ref, coverage=report['coverage'], resources=report['resources'], reused=True)
    bundle = ReferenceInputs(settings, plan)
    admission = qualification(bundle)
    tasks = history_tasks(bundle)
    if not write:
        return dict(plan_hash=digest, tasks=len(tasks), admission=admission, months=len(bundle.periods))
    root.mkdir(parents=True, exist_ok=True)
    if (root/'manifest.json').exists():
        return read_reference(settings, file_reference(settings, root/'manifest.json'))
    if not (root/'plan.json').exists():
        json_new(root/'plan.json', plan)
        json_new(root/'admission.json', admission)
    elif json.loads((root/'plan.json').read_text(encoding='utf-8')) != plan:
        raise ValueError('注册方案冲突')
    started = time.monotonic()
    collection = collect(settings, tasks, allow_http=allow_http, progress=progress, peak_memory=peak_memory)
    collection_ref = file_reference(settings, collection)
    result = bundle.reader.json(collection_ref)
    if any(x['status'] == 'ERROR' for x in result['results']):
        raise ValueError('采集有失败任务，禁止发布；再次运行按哈希复用已完成Raw')
    items = {x['task']['id']:x for x in result['results']}
    outputs, coverage = {}, []
    for period in bundle.periods:
        frames = []
        for identifier, item in items.items():
            if identifier.startswith('shares_'+period+'_'):
                frame, _ = read_raw(bundle.reader, item['record'])
                requested = item['task']['params']
                if not frame.empty and (not set(frame.symbol).issubset(requested['symbol']) or
                    not frame.date.between(requested['start_date'].replace('-',''),requested['end_date'].replace('-','')).all()):
                    raise ValueError('股本返回超出所请求代码/日期范围')
                frames.append(frame)
        raw = pd.concat(frames, ignore_index=True)
        anchor, price = bundle.month(period)
        caps = share_capital(raw, anchor, price)
        indices, _ = read_raw(bundle.reader, items['index_'+period]['record'])
        params = items['index_'+period]['task']['params']
        idx = index_prices(indices, plan['index_symbols'], bundle.calendar, params['start_date'], params['end_date'])
        caps['retrieved_at'] = result['completed_at']
        idx['retrieved_at'] = result['completed_at']
        for name, frame in [('capital_'+period, caps), ('indices_'+period, idx)]:
            path = root/(name+'.parquet')
            input_digest = fingerprint([v['record'] for k,v in items.items()
                if k.startswith('shares_'+period+'_') or k == 'index_'+period])
            if path.exists():
                # 只复用带有独立验收清单和原来源指纹的分区。
                saved = json.loads(path.with_suffix('.json').read_text(encoding='utf-8'))
                if saved['plan_hash'] != digest or saved.get('input_digest') != input_digest or sha256(path) != saved['output']['sha256']:
                    raise ValueError('中断分区来源/哈希冲突')
            else:
                info = parquet_new(frame, path)
                json_new(path.with_suffix('.json'), dict(plan_hash=digest, input_digest=input_digest,
                    output=file_reference(settings,path), rows=info['rows']))
            outputs[name] = file_reference(settings, path)
        coverage.append(dict(period=period, anchor_rows=len(anchor), raw_share_rows=len(raw),
            valid_cap_rows=int(caps.total_cap_a_quote_cny.notna().sum()),
            missing_reasons={str(k):int(v) for k,v in caps.missing_reason.value_counts(dropna=False).items()},
            mixed_share_class_rows=int(caps.mixed_share_classes.fillna(False).sum()), index_rows=len(idx)))
        progress(f'published partition {period} {coverage[-1]}')
    bundle.reader.confirm_unchanged()
    manifest = dict(schema_version=1, kind='research_reference_dataset_v1', status='complete', research_ready=False,
        plan=plan, plan_hash=digest, qualification=admission, collection=collection_ref,
        outputs=outputs, coverage=coverage, calendar=bundle.calendar_snapshot,
        protected_inputs=list(bundle.reader.inputs.values()),
        code={p.name:sha256(p) for p in [Path(__file__), Path(__file__).with_name('reference_quality.py'), Path(__file__).with_name('reference_data.py')]},
        git_commit=subprocess.check_output(['git','rev-parse','HEAD'], env=dict(os.environ),cwd=PROJECT_ROOT,text=True).strip(),
        resources=dict(elapsed_seconds=time.monotonic()-started, peak_working_set_bytes=peak_memory(),
            input_files=len(bundle.reader.inputs), input_file_bytes=sum(p.stat().st_size for p in bundle.reader.inputs),
            output_bytes=sum((settings.warehouse/r['path']).stat().st_size for r in outputs.values())),
        known_limits=['share_data_not_PIT_verified','total_cap_uses_A_quote_proxy_for_all_shares',
            'industry_not_admitted','index_price_return_excludes_reinvestment_and_trading_costs'],
        created_at=utc_now())
    json_new(root/'manifest.json', manifest)
    return dict(reference=file_reference(settings, root/'manifest.json'), coverage=coverage, resources=manifest['resources'])


def read_reference(settings, ref, *, reader=None):
    # 诊断传入同一reader，使来源校验、使用中保护及输入体积统计覆盖同一范围。
    if reader is None:
        reader = FrozenReader(settings)
    manifest = reader.json(ref)
    if (manifest.get('schema_version') != 1 or manifest.get('research_ready') is not False
        or manifest.get('kind') != 'research_reference_dataset_v1' or manifest.get('status') != 'complete'
        or not manifest.get('outputs') or not manifest.get('protected_inputs')
        or fingerprint(manifest['plan']) != manifest['plan_hash']
        or Path(ref['path']).parent.name != manifest['plan_hash']):
        raise ValueError('不是完整参考数据清单')
    for source in manifest['protected_inputs']:
        reader.file(source, data_root=source.get('root') == 'data_root')
    for source in manifest['outputs'].values():
        reader.file(source)
    return manifest
