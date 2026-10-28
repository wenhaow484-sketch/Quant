"""复用月度内容对象，以一个事务切换本轮Core/Mart候选清单。"""
import hashlib
import json
from pathlib import Path
import uuid

import duckdb

from .bulk_dataset import BULK_POLICY, CORE_TABLES
from .bulk_tasks import bulk_settings, runner_lock
from .config import within_root
from .lake import Lake, json_new, sha256, utc_now
from .research_storage import attach_monthly_views, write_monthly_snapshot


def output_roots(settings):
    return (within_root(settings.core, 'bulk_candidate/pilot_202306'),
            within_root(settings.mart, 'candidate/bulk_202306'))


def publish_bulk_pilot(settings, core, mart, report, *, before_commit=None):
    if report.get('structural_pass') is not True or report.get('research_ready') is not False:
        raise ValueError('质量门未通过，不能切换候选快照')
    if set(core) != set(CORE_TABLES) or set(mart) != {'dataset'}:
        raise ValueError('候选表范围不符')
    core_root, mart_root = output_roots(settings)
    with runner_lock(settings):
        first = write_monthly_snapshot(settings, core, report['inputs'], root=core_root,
                                       allowed_tables=CORE_TABLES, policy_version=BULK_POLICY, acquire_lock=False)
        second = write_monthly_snapshot(settings, mart, report['inputs'], root=mart_root,
                                        allowed_tables=('dataset',), policy_version=BULK_POLICY, acquire_lock=False)
        identity = {'core': first['fingerprint'], 'mart': second['fingerprint'],
                    'quality': report, 'policy': BULK_POLICY}
        publication = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        # 新文件失败或未登记时，不会影响已发布指针；旧分区和旧清单始终保留。
        with Lake(bulk_settings(settings)) as lake:
            con = lake.con
            con.execute('CREATE TABLE IF NOT EXISTS bulk_publications(publication_id VARCHAR PRIMARY KEY,created_at VARCHAR,core_manifest VARCHAR,core_sha256 VARCHAR,mart_manifest VARCHAR,mart_sha256 VARCHAR,quality_path VARCHAR,quality_sha256 VARCHAR)')
            con.execute('CREATE TABLE IF NOT EXISTS current_bulk(tag VARCHAR PRIMARY KEY,publication_id VARCHAR)')
            prior = con.execute('SELECT 1 FROM bulk_publications WHERE publication_id=?', [publication]).fetchone()
            quality_path = settings.reports / ('bulk_quality_' + publication + '.json')
            if quality_path.exists():
                if json.loads(quality_path.read_text(encoding='utf-8')) != report:
                    raise ValueError('质量报告指纹冲突')
            else:
                json_new(quality_path, report)
            con.execute('BEGIN TRANSACTION')
            try:
                attach_monthly_views(con, core_root, first['manifest'], table_names=CORE_TABLES, schema='pilot_core')
                attach_monthly_views(con, mart_root, second['manifest'], table_names=('dataset',), schema='pilot_mart')
                if before_commit:
                    before_commit()
                con.execute('INSERT INTO bulk_publications VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                    [publication, utc_now(), lake.relative(Path(first['manifest'])), sha256(first['manifest']),
                     lake.relative(Path(second['manifest'])), sha256(second['manifest']), lake.relative(quality_path), sha256(quality_path)])
                con.execute("INSERT INTO current_bulk VALUES ('pilot',?) ON CONFLICT(tag) DO UPDATE SET publication_id=excluded.publication_id", [publication])
                con.execute('COMMIT')
            except BaseException:
                con.execute('ROLLBACK')
                raise
        result = {'publication_id': publication, 'core': first, 'mart': second, 'new_publication': not bool(prior),
                  'quality_report': str(quality_path), 'research_ready': False}
        run_path = settings.reports / ('bulk_publication_run_' + uuid.uuid4().hex + '.json')
        json_new(run_path, result)
        result['run_report'] = str(run_path)
        return result


def query_bulk_pilot(settings, sql, publication_id=None):
    statements = duckdb.extract_statements(sql)
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise ValueError('只接受一个SELECT')
    with duckdb.connect(str(bulk_settings(settings).catalog), read_only=True) as catalog:
        if publication_id:
            row = catalog.execute('SELECT core_manifest,core_sha256,mart_manifest,mart_sha256,quality_path,quality_sha256 FROM bulk_publications WHERE publication_id=?', [publication_id]).fetchone()
        else:
            row = catalog.execute("SELECT core_manifest,core_sha256,mart_manifest,mart_sha256,quality_path,quality_sha256 FROM bulk_publications JOIN current_bulk USING(publication_id) WHERE tag='pilot'").fetchone()
    if not row:
        raise ValueError('没有所选候选发布')
    paths = []
    for path, digest in zip(row[::2], row[1::2]):
        target = within_root(settings.warehouse, path)
        if sha256(target) != digest:
            raise ValueError('发布清单或质量报告哈希不符')
        paths.append(target)
    core_root, mart_root = output_roots(settings)
    with duckdb.connect() as con:
        attach_monthly_views(con, core_root, paths[0], table_names=CORE_TABLES, schema='pilot_core')
        attach_monthly_views(con, mart_root, paths[1], table_names=('dataset',), schema='pilot_mart')
        return con.execute(sql).fetchdf()
