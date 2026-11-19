"""显式预览、登记和针对冻结行情版本的增量公式计算。"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import duckdb
import pandas as pd

from . import market_formula
from .config import PROJECT_ROOT
from .lake import json_new, parquet_new, sha256
from .lab_store import active_process
from .locking import exclusive_file_lock
from .market_formula import FLAGS, KEYS, compile_formula, evaluate_formula
from .market_month import file_reference
from .published_experiments import PublicationReader


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


_LOADED_SOURCES = [market_formula.INTERPRETER_SHA256, sha256(__file__)]


def _engine():
    if _LOADED_SOURCES != [sha256(market_formula.__file__), sha256(__file__)]:
        raise ValueError('公式引擎文件已变更，请重新启动工作台或计算进程')
    return _digest(_LOADED_SOURCES)


def _read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def _replace(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.partial-' + uuid4().hex)
    try:
        json_new(temporary, record)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _draft_file():
    return PROJECT_ROOT / '.quant-workbench' / 'market_formula_draft.json'


def load_draft():
    path = _draft_file()
    return _read(path) if path.is_file() else {'name': '', 'expression': ''}


def save_draft(name, expression):
    if not isinstance(name, str) or not isinstance(expression, str) or len(name) > 80 or len(expression) > 512:
        raise ValueError('草稿名称最长 80 个字符，表达式最长 512 个字符')
    record = {'name': name, 'expression': expression}
    _replace(_draft_file(), record)
    return record


def _directory(settings):
    return settings.mart / 'market_formula_v1'


def _job_dir(settings, market_ref):
    version = market_ref['sha256']
    if not re.fullmatch('[0-9a-f]{64}', version):
        raise ValueError('行情版本指纹无效')
    return settings.state / 'market_formula_v1' / 'jobs'


def _market(reader, reference):
    manifest = reader.json(reference)
    if manifest.get('kind') != 'market_factor_history_v1':
        raise ValueError('请选择已登记的行情因子历史发布')
    return manifest


def _context(manifest, period, lookback):
    if period not in manifest['months'] or not re.fullmatch(r'[0-9]{4}-[0-9]{2}', period):
        raise ValueError('所选月份尚未发布行情')
    cursor = pd.Period(period, freq='M')
    inputs, days = [], []
    remaining = lookback
    while str(cursor) in manifest['months']:
        month = manifest['months'][str(cursor)]
        calendar = month['calendar']
        if (not calendar or calendar != sorted(set(calendar)) or
                any(not day.startswith(str(cursor) + '-') for day in calendar)):
            raise ValueError('月交易日历与分区不符')
        selected = calendar if str(cursor) == period else calendar[-remaining:]
        inputs.insert(0, {'period': str(cursor), 'data': month['data'], 'calendar': selected})
        days = selected + days
        if str(cursor) != period:
            remaining -= len(selected)
        if remaining == 0:
            break
        cursor -= 1
    return inputs, days


def _calculate(reader, formula, inputs, days, period):
    columns = ', '.join(KEYS + FLAGS + list(formula.fields))
    frames = []
    with duckdb.connect(config={'threads': 2}) as con:
        for part in inputs:
            path = reader.file(part['data'])
            frames.append(con.execute(
                f'SELECT {columns} FROM read_parquet(?) WHERE trade_date >= ?',
                [str(path), pd.Timestamp(part['calendar'][0])]).df())
    data = evaluate_formula(formula, pd.concat(frames, ignore_index=True), days)
    return data.loc[pd.to_datetime(data.trade_date).dt.strftime('%Y-%m').eq(period)].reset_index(drop=True)


def preview_formula(settings, market_ref, expression, month):
    reader = PublicationReader(settings)
    formula = compile_formula(expression)
    inputs, days = _context(_market(reader, market_ref), month, formula.lookback)
    return _calculate(reader, formula, inputs, days, month)


def _statistics(frame, calendar):
    eligible = frame[frame.entry_candidate.eq(True)]
    table = eligible.groupby(['trade_date', 'status'], observed=True).size().unstack(fill_value=0)
    table.index = pd.to_datetime(table.index)
    table = table.reindex(pd.to_datetime(calendar), fill_value=0)
    daily = []
    for date, row in table.iterrows():
        counts = {str(k): int(v) for k, v in row.items() if v}
        daily.append(dict(trade_date=date.strftime('%Y-%m-%d'), eligible=sum(counts.values()),
                          valid=counts.pop('valid', 0), reasons=counts))
    totals = {str(k): int(v) for k, v in table.sum().items() if v}
    return dict(days=len(calendar), rows=len(frame), candidates=len(eligible),
                valid=totals.pop('valid', 0), missing_reasons=totals, daily=daily)


def _definition(name, expression):
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
        raise ValueError('请输入 1 到 80 个字符的名称')
    formula = compile_formula(expression)
    body = dict(kind='market_formula_definition_v1', name=name.strip(), expression=formula.expression,
                engine=_engine(), fields=list(formula.fields), lookback=formula.lookback)
    return body | {'key': 'formula_' + _digest(body)}


def _definitions(settings):
    for path in sorted((_directory(settings) / 'definitions').glob('formula_*.json')):
        body = _read(path)
        key = body['key']
        if key != path.stem or key != 'formula_' + _digest({k: v for k, v in body.items() if k != 'key'}):
            raise ValueError('公式定义与文件指纹不一致')
        yield body, file_reference(settings, path)


def _job(settings, market_ref, body, definition):
    path = _job_dir(settings, market_ref) / (_digest([market_ref['sha256'], body['key']]) + '.json')
    job = _read(path) if path.is_file() else dict(
        key=body['key'], name=body['name'], expression=body['expression'], definition=definition,
        market_ref=market_ref, months={}, state='registered', error='')
    if job['market_ref'] != market_ref or job['definition'] != definition:
        raise ValueError('公式任务引用不符')
    return path, job


def formula_catalog(settings, market_ref):
    _market(PublicationReader(settings), market_ref)
    return {body['key']: _job(settings, market_ref, body, ref)[1] for body, ref in _definitions(settings)}


def _publish_month(settings, reader, manifest, definition, period, lookback, formula):
    inputs, days = _context(manifest, period, lookback)
    provenance = dict(kind='market_formula_month_v1', period=period, definition=definition, inputs=inputs)
    # 输入只包含影响此月的窗口；新增无关月份即可复用此前结果。
    partition = _directory(settings) / 'partitions' / _digest(provenance)
    target = partition / 'month.json'
    if not target.is_file():
        if formula is None:
            return None
        partition.parent.mkdir(parents=True, exist_ok=True)
        output = _calculate(reader, formula, inputs, days, period)
        with TemporaryDirectory(dir=partition.parent, prefix='.staging-') as staging:
            stage = Path(staging) / 'partition'
            data_path = stage / 'values.parquet'
            metrics = parquet_new(output, data_path)
            ref = dict(path=(partition / data_path.name).relative_to(settings.warehouse).as_posix(),
                       sha256=metrics['sha256'])
            record = provenance | dict(data=ref, statistics=_statistics(output, manifest['months'][period]['calendar']))
            json_new(stage / 'month.json', record)
            json_new(stage / 'receipt.json', {'sha256': sha256(stage / 'month.json')})
            os.rename(stage, partition)
    ref = {'path': target.relative_to(settings.warehouse).as_posix(),
           'sha256': _read(partition / 'receipt.json')['sha256']}
    record = reader.json(ref)
    if not all(record.get(k) == v for k, v in provenance.items()):
        raise ValueError('已有月份产物与公式依赖不符')
    reader.file(record['data'])
    for part in inputs:
        reader.file(part['data'])
    return ref


def _run(settings, market_ref, manifest, body, definition, reader):
    lock = settings.state / 'market_formula_v1' / 'locks' / (body['key'] + '.lock')
    with exclusive_file_lock(lock, timeout=3600):
        path, job = _job(settings, market_ref, body, definition)
        if job['state'] == 'complete' and set(job['months']) == set(manifest['months']):
            return
        if job['state'] == 'requires_migration' and body['engine'] != _engine():
            return
        try:
            # 能匹配旧依赖的月份继续使用原产物。新增或修订月只能由相同引擎计算。
            formula = compile_formula(body['expression']) if body['engine'] == _engine() else None
            job.update(state='running', error='')
            _replace(path, job)
            for period in sorted(manifest['months']):
                ref = _publish_month(settings, reader, manifest, definition, period, body['lookback'], formula)
                if ref is None:
                    continue
                if period in job['months'] and job['months'][period] != ref:
                    raise ValueError('同一行情和公式版本已绑定不同的月产物')
                if period not in job['months']:
                    job['months'][period] = ref
                    _replace(path, job)
            if set(job['months']) == set(manifest['months']):
                job['state'] = 'complete'
            else:
                job.update(state='requires_migration', error='当前行情含旧引擎未发布的月份，请按当前引擎重新登记公式版本')
        except Exception as exc:
            job.update(state='failed', error=str(exc)[:300])
            raise
        finally:
            _replace(path, job)


def sync_formulas(settings, market_ref, *, key=None):
    """补齐该冻结版中每个已登记公式的所需月份。失败记录独立，保留已完成分区。"""
    reader = PublicationReader(settings)
    manifest = _market(reader, market_ref)
    failures = []
    found = False
    for body, definition in _definitions(settings):
        if key is None or key == body['key']:
            found = True
            try:
                _run(settings, market_ref, manifest, body, definition, reader)
            except Exception as exc:
                failures.append(f"{body['key']} {exc}")
    if key is not None and not found:
        raise ValueError('公式定义未登记')
    if failures:
        raise RuntimeError('；'.join(failures))
    return formula_catalog(settings, market_ref)


def publish_formula(settings, market_ref, name, expression):
    """登记不可变公式并启动本地进程；仅传校验引用与标识，公式不作为命令文本。"""
    _market(PublicationReader(settings), market_ref)
    body = _definition(name, expression)
    folder = _directory(settings) / 'definitions'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (body['key'] + '.json')
    try:
        json_new(path, body)
    except FileExistsError:
        if _read(path) != body:
            raise ValueError('已有公式定义冲突') from None
    job_path, job = _job(settings, market_ref, body, file_reference(settings, path))
    if job['state'] != 'complete':
        command = [sys.executable, '-B', str(PROJECT_ROOT / 'scripts/market_formula.py'),
                   '--market-path', market_ref['path'], '--market-sha256', market_ref['sha256'],
                   '--key', body['key']]
        launch = job_path.with_suffix('.launch')
        with exclusive_file_lock(job_path.with_suffix('.launch.lock'), timeout=5):
            if launch.is_file() and active_process(_read(launch)['pid']):
                return job
            try:
                proc = subprocess.Popen(command, cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                                        start_new_session=os.name != 'nt',
                                        env=os.environ | {'QUANT_CONFIG': str(settings.config_path),
                                                          'QUANT_DATA_ROOT': str(settings.data_root)})
                _replace(launch, {'pid': proc.pid})
            except OSError as exc:
                job.update(state='failed', error=str(exc)[:300])
                _replace(job_path, job)
                raise
    return job
