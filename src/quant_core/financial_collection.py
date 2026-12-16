"""按报告期/历史代码分批取全部版本。采集与报表历史用途审核分开。"""

from collections import Counter
from datetime import date
import json
from pathlib import Path

import duckdb

import pandas as pd

from .financial_fields import KEYS, PROJECTION
from .config import PROJECT_ROOT
from .infra.hashing import fingerprint
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .infra.artifacts import json_new
from .lake import request_key
from .infra.hashing import sha256
from .reference_build import load_reference_plan
from .reference_quality import read_raw
from .replay_inputs import FrozenReader


def report_task(name, symbols, first, last, cutoff, *, fields=None, latest=False):
    if not symbols or first > last:
        raise ValueError('财报任务需要非空证券范围和顺序正确的报告期')
    date.fromisoformat(cutoff)
    return dict(
        id=name,
        method='get_fina_reports',
        params=dict(
            symbol=list(symbols),
            start_quarter=first,
            end_quarter=last,
            date=cutoff,
            is_latest=latest,
            fields=list(PROJECTION if fields is None else fields),
        ),
    )


def pilot_tasks(cutoff):
    # 普通企业、银行、保险、历史退市、招股前史/多版本，含公开文档展示的同日重复案例。
    codes = ['000001.SZ', '600519.SH', '601318.SH', '002411.SZ', '688795.SH', '300750.SZ']

    def task(name, symbols=codes, first='2023q1', last='2024q4', day=cutoff, **kwargs):
        return report_task(name, symbols, first, last, day, **kwargs)

    return [
        task('full'),
        task('left', codes[:3]),
        task('right', codes[3:]),
        task('early', last='2023q4'),
        task('late', first='2024q1'),
        task('latest', latest=True),
        task('before', day='2023-10-20'),
        task('after', day='2023-10-21'),
        task('revised', day='2024-10-26'),
        task('no_filing', ['002411.SZ'], first='2026q3', last='2026q3'),
    ]


def normalized(frame, task):
    if frame.empty:
        if len(frame.columns) and set(frame.columns) != set(task['params']['fields']):
            raise ValueError('空财报响应schema与投影不符')
        return pd.DataFrame(columns=task['params']['fields'])
    p = task['params']
    if set(frame.columns) != set(p['fields']):
        raise ValueError('财报响应列与请求范围不符')
    out = frame[p['fields']].copy()
    day = pd.to_datetime(out.date, format='%Y%m%d', errors='raise')
    if (
        out[KEYS].isna().any().any()
        or not out.symbol.isin(p['symbol']).all()
        or not out.quarter.str.fullmatch(r'20\d{2}q[1-4]').all()
        or not out.quarter.between(p['start_quarter'], p['end_quarter']).all()
        or not out.if_adjusted.isin([0, 1]).all()
        or (day > p['date']).any()
        or (day < pd.PeriodIndex(out.quarter, freq='Q').end_time.normalize()).any()
    ):
        raise ValueError('财报响应超出代码、报告期、版本或公告截止边界')
    return out


class HistoricalScope:
    """从原验收绑定的完整 Mart 取证券并集，绝不按可买、ST或特征状态裁剪。"""

    def __init__(self, settings):
        self.reader = FrozenReader(settings)
        plan = load_reference_plan(PROJECT_ROOT / 'config/research_reference_v1.json')
        self.inputs = plan['inputs']
        baseline = self.reader.json(self.inputs['baseline'])
        history = self.reader.json(self.inputs['acceptance'])
        if baseline['acceptance'] != self.inputs['acceptance']:
            raise ValueError('基线不属于指定历史验收')
        self.months = {}
        for ref in baseline['partitions']:
            month = self.reader.json(ref)
            period = month['period']
            if month['acceptance'] != self.inputs['acceptance'] or period in self.months:
                raise ValueError('历史财报范围月份重复或来源不符')
            self.months[period] = self.reader.file(month['partition'])
        if set(history['monthly']) != set(self.months):
            raise ValueError('财报采集范围缺少冻结月份')
        with duckdb.connect() as con:
            self.identities = con.execute(
                """
                SELECT stock_code, security_id, min(trade_date) AS first_observed,
                       max(trade_date) AS last_observed
                FROM read_parquet(?) GROUP BY ALL ORDER BY stock_code
            """,
                [[str(p) for p in self.months.values()]],
            ).df()
        ids = self.identities
        if (
            ids.isna().any().any()
            or ids.stock_code.duplicated().any()
            or not ids.stock_code.str.fullmatch(r'\d{6}\.(SH|SZ)').all()
        ):
            raise ValueError('冻结池历史代码/稳定身份不明确')
        self.codes = ids.stock_code.tolist()


def collection_frames(settings, path, tasks):
    """逐项校验方案、Raw 参数、哈希和内容。失败任务必须在新运行恢复。"""
    reader = FrozenReader(settings)
    report = json.loads(Path(path).read_text(encoding='utf-8'))
    if [x['task'] for x in report['results']] != tasks or sha256(
        Path(path).with_name('request_plan.json')
    ) != report['plan_sha256']:
        raise ValueError('财报采集清单和冻结请求不符')
    for item in report['results']:
        if item['status'] not in ('OK', 'EMPTY'):
            raise ValueError(f"财报请求 {item['task']['id']} 受阻: {item['category']}")
        frame, meta = read_raw(reader, item['record'])
        if (
            meta['params'] != item['task']['params']
            or meta['method'] != 'get_fina_reports'
            or request_key(meta['method'], meta['params']) != item['record']['request_key']
            or meta['request_key'] != item['record']['request_key']
            or not meta['fetched_at'] == item['record']['fetched_at'] == item['fetched_at']
            or meta['batch_id'] != item['record']['batch_id']
            or len(frame) != item['rows']
        ):
            raise ValueError('财报Raw批次、参数或行数不一致')
        yield item, normalized(frame, item['task'])


def multiset(frame, columns):
    # 缺值使用同一记号，保留完全重复行的次数；忽略不同切片产生的 int/float dtype。
    return Counter(
        tuple(None if pd.isna(v) else v for v in row)
        for row in frame[columns].itertuples(index=False, name=None)
    )


def check_pilot(settings, path, cutoff):
    frames = {
        item['task']['id']: frame for item, frame in collection_frames(settings, path, pilot_tasks(cutoff))
    }
    full = frames['full']
    if not set(full.symbol) == set(pilot_tasks(cutoff)[0]['params']['symbol']):
        raise ValueError('代表性财报缺少案例')
    truth = multiset(full, PROJECTION)
    for a, b in [('left', 'right'), ('early', 'late')]:
        if truth != multiset(frames[a], PROJECTION) + multiset(frames[b], PROJECTION):
            raise ValueError('财报拆分的值或重复次数不一致')
    for name, end in [('before', '20231020'), ('after', '20231021'), ('revised', '20241026')]:
        if multiset(full[full.date <= end], PROJECTION) != multiset(frames[name], PROJECTION):
            raise ValueError('截止日未按当时版本返回')
    if (
        not frames['no_filing'].empty
        or not len(frames['before']) < len(frames['after'])
        or not len(frames['latest']) < len(full)
        or not (multiset(frames['latest'], PROJECTION) <= truth)
    ):
        raise ValueError('缺报、首发或最新/全部版本核验失败')
    latest = frames['latest'].set_index(['symbol', 'quarter']).date.sort_index()
    observed = full.groupby(['symbol', 'quarter']).date.max().sort_index()
    if not latest.index.is_unique or not latest.equals(observed):
        raise ValueError('is_latest与按报告期的最大披露日期不符')
    return {key: len(frame) for key, frame in frames.items()}


def windows(first, cutoff):
    terminal = pd.Period(cutoff, freq='Q')
    # 尚未结束的季度不可能已经披露完整报告。
    if terminal.end_time.date() > date.fromisoformat(cutoff):
        terminal -= 1
    start = pd.Period(first, freq='Q')
    if start > terminal:
        raise ValueError('财报前史晚于截止时间')
    while start <= terminal:
        end = min(pd.Period(f'{start.year + 1}Q4', freq='Q'), terminal)
        yield str(start).lower(), str(end).lower()
        start = end + 1


def bulk_tasks(codes, first, cutoff, size):
    if not 2 <= size <= 400 or len(codes) != len(set(codes)):
        raise ValueError('财报批次或证券键错误')
    tasks = []
    for start, end in windows(first, cutoff):
        for offset in range(0, len(codes), size):
            group = codes[offset : offset + size]
            name = f'{start}_{end}_{offset:05d}'
            tasks.append(report_task(name, group, start, end, cutoff))
            # 每批独立拆半请求业务键，重复次数也须相等；避免只验首批就接受截断。
            for i, part in enumerate((group[::2], group[1::2])):
                if part:
                    tasks.append(report_task(name + f'_keys{i}', part, start, end, cutoff, fields=KEYS))
    return tasks


def audit_versions(settings, *, allow_http=True):
    from .reference_data import collect

    symbols = pilot_tasks('2026-11-06')[0]['params']['symbol']
    tasks = [
        report_task('all_columns', symbols, '2023q1', '2024q4', '2026-11-06', fields=[]),
        report_task('projection', symbols, '2023q1', '2024q4', '2026-11-06'),
        report_task('pre_change', ['600519.SH'], '2022q4', '2022q4', '2024-04-02'),
        report_task('post_change', ['600519.SH'], '2022q4', '2022q4', '2024-04-03'),
        report_task(
            'old_document_case',
            ['688795.SH'],
            '2024q1',
            '2026q1',
            '2025-11-14',
            fields=KEYS
            + [
                'bs_acct_payable',
                'is_adj_credit_impair',
                'cfs_cash_inflow_operating',
                'cfs_cash_oth_operating',
            ],
        ),
        dict(
            id='documented_actual_date',
            method='get_stock_disclosure_date',
            params=dict(
                symbol=['000001.SZ', '600519.SH'],
                start_date='2023-01-01',
                end_date='2023-12-31',
                fields=['symbol', 'end_date', 'actual_disclosure_date', 'expected_disclosure_date'],
            ),
        ),
    ]
    path = collect(settings, tasks, allow_http=allow_http)
    reader = FrozenReader(settings)
    frames = []
    disclosure_probe = {}
    for task, item in zip(tasks, json.loads(path.read_text(encoding='utf-8'))['results'], strict=True):
        if item['task'] != task:
            raise ValueError('版本调查来源不符')
        if task['id'] == 'documented_actual_date':
            disclosure_probe = dict(
                status=item['status'],
                columns=item.get('columns', []),
                rows=item.get('rows'),
                failure=item.get('category'),
                actual_date_nonnull=None,
            )
            if item.get('record'):
                frame, _ = read_raw(reader, item['record'])
                if 'actual_disclosure_date' in frame:
                    disclosure_probe['actual_date_nonnull'] = int(frame.actual_disclosure_date.notna().sum())
            continue
        if item['status'] not in ('OK', 'EMPTY'):
            raise ValueError('全列/版本资格请求未完成')
        raw, meta = read_raw(reader, item['record'])
        if meta['params'] != task['params']:
            raise ValueError('版本审查与Raw输入不符')
        frames.append(raw)
    full, projection, before, after, case = frames
    if multiset(full, PROJECTION) != multiset(projection, PROJECTION):
        raise ValueError('投影导致真实行数/版本/值发生变化')
    if (
        multiset(after[after.date < '20240403'], PROJECTION) != multiset(before, PROJECTION)
        or not after.date.eq('20240403').any()
    ):
        raise ValueError('财报重述的前后截止查询不一致')
    out = path.with_name('financial_version_checks.json')
    json_new(
        out,
        dict(
            kind='financial_version_checks_v1',
            collection=file_reference(settings, path),
            all_columns=len(full.columns),
            projected_columns=len(PROJECTION),
            matched_rows=len(full),
            before=len(before),
            after=len(after),
            old_document_case_rows=len(case),
            disclosure_probe=disclosure_probe,
            old_document_case_same_day_rows=(
                int(case.duplicated(['symbol', 'quarter', 'date'], keep=False).sum()) if len(case) else 0
            ),
        ),
    )
    return out


def bind_collection(settings, path):
    """相同的业务范围与不可变Raw集合绑定同一收据；新的运行时间不复制派生数据。"""
    reader = FrozenReader(settings)
    receipt = reader.json(file_reference(settings, path))
    if receipt['kind'] != 'financial_collection_v1':
        raise ValueError('不是财报采集收据')
    bound = {k: receipt[k] for k in ('inputs', 'first', 'cutoff', 'batch_size', 'scope_codes')}
    for name in ('pilot', 'capacity', 'collection'):
        report = reader.json(receipt[name])
        if any(i['status'] not in ('OK', 'EMPTY') for i in report['results']):
            raise ValueError('部分采集不能绑定为完整收据')
        bound[name] = [
            (i['task']['id'], i['record']['request_key'], i['record']['manifest_sha256'])
            for i in report['results']
        ]
    digest = fingerprint(bound)
    directory = settings.reports / 'financial_collections_v1' / digest
    directory.mkdir(parents=True, exist_ok=True)
    output = directory / 'financial_collection.json'
    with exclusive_file_lock(directory / 'receipt.lock'):
        if output.exists():
            saved = json.loads(output.read_text(encoding='utf-8'))
            if saved.get('source_key') != digest:
                raise ValueError('已绑定的财报采集收据冲突')
            # 原收据的三份运行见证仍须完整，不能默换为另一运行。
            for name in ('pilot', 'capacity', 'collection'):
                reader.file(saved[name])
        else:
            json_new(output, receipt | {'source_key': digest})
    return output
