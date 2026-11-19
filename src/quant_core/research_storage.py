"""研究候选的内容寻址月分区；不修改主 catalog，不覆盖旧快照。"""
import hashlib
import json
from pathlib import Path
import time

import duckdb

from .codec import encode_frame
from .config import within_root
from .lake import json_new, parquet_new, quote, sha256
from .research_dataset import POLICY_VERSION


def _digest(frame):
    stored, metadata = encode_frame(frame.reset_index(drop=True))
    return hashlib.sha256(json.dumps(metadata, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def write_research_snapshot(settings, tables, inputs):
    return write_monthly_snapshot(settings,tables,inputs,root=within_root(settings.mart,'candidate/sh_sz'),
                                  allowed_tables=('universe','dataset','coverage'),policy_version=POLICY_VERSION)


def write_monthly_snapshot(settings,tables,inputs,*,root,allowed_tables,policy_version,acquire_lock=True,lock_timeout=0):
    root=Path(root).resolve()
    if root in (settings.core,settings.mart) or not (root.is_relative_to(settings.core) or root.is_relative_to(settings.mart)):
        raise ValueError('候选输出目录越界')
    root.mkdir(parents=True, exist_ok=True)
    settings.state.mkdir(parents=True, exist_ok=True)
    lock = settings.state / 'writer.lock'
    if acquire_lock:
        deadline = time.monotonic() + lock_timeout
        while True:
            try:
                handle = lock.open('x', encoding='utf-8')
                break
            except FileExistsError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.5, remaining))
    created, reused = 0, 0
    try:
        if acquire_lock:
            with handle:
                handle.write('research_candidate')
        records = []
        for name, frame in sorted(tables.items()):
            if name not in allowed_tables or 'trade_date' not in frame:
                raise ValueError('非法候选表')
            if frame.trade_date.isna().any():
                raise ValueError('分区日期为空')
            keys = ['trade_date'] + (['stock_code'] if 'stock_code' in frame else [])
            if frame.duplicated(keys).any():
                raise ValueError('候选业务键重复')
            partitions = frame.groupby(pd_month(frame.trade_date), sort=True) if len(frame) else [('empty', frame)]
            for month, part in partitions:
                part = part.sort_values(keys).reset_index(drop=True)
                digest = _digest(part)
                relative = f'objects/{name}/{month}/{digest}.parquet'
                path = within_root(root, relative)
                if path.exists():
                    with duckdb.connect() as con:
                        existing = con.execute('SELECT * FROM read_parquet(?, hive_partitioning=false)', [str(path)]).fetchdf()
                    # 存储类型的读回应数值等价；同时验证完整文件哈希写入当前清单。
                    import pandas as pd
                    pd.testing.assert_frame_equal(existing, part, check_dtype=False, check_exact=True)
                    reused += 1
                else:
                    parquet_new(part, path)
                    created += 1
                records.append({'table': name, 'month': month, 'path': relative, 'rows': len(part),
                                'content_sha256': digest, 'sha256': sha256(path)})
        fingerprint = hashlib.sha256(json.dumps({'policy': policy_version, 'files': records, 'inputs': inputs}, sort_keys=True).encode()).hexdigest()
        snapshot = {'policy_version': policy_version, 'fingerprint': fingerprint, 'research_ready': False,
                    'files': records, 'inputs': inputs}
        manifest = within_root(root, 'snapshots/' + fingerprint + '.json')
        manifest.parent.mkdir(parents=True, exist_ok=True)
        if manifest.exists():
            if json.loads(manifest.read_text(encoding='utf-8')) != snapshot:
                raise ValueError('快照指纹冲突')
        else:
            json_new(manifest, snapshot)
        return {'manifest': str(manifest), 'fingerprint': fingerprint,
                'created_partitions': created, 'reused_partitions': reused, 'research_ready': False}
    finally:
        if acquire_lock:
            lock.unlink()


def pd_month(dates):
    return dates.dt.strftime('year=%Y/month=%m')


def query_research_snapshot(settings, manifest, sql):
    root = within_root(settings.mart, 'candidate/sh_sz')
    return query_monthly_snapshot(root,manifest,sql,table_names=('universe','dataset','coverage'),schema='sample')


def query_monthly_snapshot(root,manifest,sql,*,table_names,schema):
    statements = duckdb.extract_statements(sql)
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise ValueError('只接受一个 SELECT')
    with duckdb.connect() as con:
        attach_monthly_views(con,root,manifest,table_names=table_names,schema=schema)
        return con.execute(sql).fetchdf()


def attach_monthly_views(con,root,manifest,*,table_names,schema):
    """先逐文件验哈希，再建立只读Parquet视图；不混扫其他快照。"""
    import re
    if not re.fullmatch(r'[a-z_][a-z0-9_]*',schema) or any(not re.fullmatch(r'[a-z_]+',n) for n in table_names):
        raise ValueError('非法视图名称')
    root=Path(root).resolve()
    path=Path(manifest).resolve()
    if not path.is_relative_to(root):
        raise ValueError('研究清单越界')
    snapshot=json.loads(path.read_text(encoding='utf-8'))
    if snapshot['research_ready'] is not False:
        raise ValueError('此入口只查询候选研究样本')
    con.execute('CREATE SCHEMA IF NOT EXISTS '+schema)
    for name in table_names:
        files=[]
        for record in snapshot['files']:
            if record['table'] != name:
                continue
            file=within_root(root,record['path'])
            if sha256(file) != record['sha256']:
                raise ValueError('候选 Parquet 哈希不一致')
            files.append(quote(file))
        if files:
            con.execute('CREATE OR REPLACE VIEW '+schema+'.'+name+' AS SELECT * FROM read_parquet(['+', '.join(files)+'], hive_partitioning=false)')
