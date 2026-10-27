"""研究候选的内容寻址月分区；不修改主 catalog，不覆盖旧快照。"""
import hashlib
import json
from pathlib import Path

import duckdb

from .codec import encode_frame
from .config import within_root
from .lake import json_new, parquet_new, quote, sha256
from .research_dataset import POLICY_VERSION


def _digest(frame):
    stored, metadata = encode_frame(frame.reset_index(drop=True))
    return hashlib.sha256(json.dumps(metadata, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def write_research_snapshot(settings, tables, inputs):
    root = within_root(settings.mart, 'candidate/sh_sz')
    root.mkdir(parents=True, exist_ok=True)
    settings.state.mkdir(parents=True, exist_ok=True)
    lock = settings.state / 'writer.lock'
    with lock.open('x', encoding='utf-8') as handle:
        handle.write('research_candidate')
    created, reused = 0, 0
    try:
        records = []
        for name, frame in sorted(tables.items()):
            if name not in ('universe', 'dataset', 'coverage') or 'trade_date' not in frame:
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
        fingerprint = hashlib.sha256(json.dumps({'policy': POLICY_VERSION, 'files': records, 'inputs': inputs}, sort_keys=True).encode()).hexdigest()
        snapshot = {'policy_version': POLICY_VERSION, 'fingerprint': fingerprint, 'research_ready': False,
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
        lock.unlink()


def pd_month(dates):
    return dates.dt.strftime('year=%Y/month=%m')


def query_research_snapshot(settings, manifest, sql):
    root = within_root(settings.mart, 'candidate/sh_sz')
    path = Path(manifest).resolve()
    if not path.is_relative_to(root):
        raise ValueError('研究清单越界')
    snapshot = json.loads(path.read_text(encoding='utf-8'))
    if snapshot['research_ready'] is not False:
        raise ValueError('此入口只查询候选研究样本')
    statements = duckdb.extract_statements(sql)
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise ValueError('只接受一个 SELECT')
    with duckdb.connect() as con:
        con.execute('CREATE SCHEMA sample')
        for name in ('universe', 'dataset', 'coverage'):
            files = []
            for record in snapshot['files']:
                if record['table'] != name:
                    continue
                file = within_root(root, record['path'])
                if sha256(file) != record['sha256']:
                    raise ValueError('候选 Parquet 哈希不一致')
                files.append(quote(file))
            if files:
                con.execute('CREATE VIEW sample.' + name + ' AS SELECT * FROM read_parquet([' + ','.join(files) + '], hive_partitioning=false)')
        return con.execute(sql).fetchdf()
