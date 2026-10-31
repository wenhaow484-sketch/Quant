"""独立六月候选Core发布：不可变月分区，DuckDB视图和指针同事务切换。"""
import json
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_month import MONTH_POLICY, MONTH_CAMPAIGN, fingerprint, month_settings, month_campaign, read_pool_review
from .bulk_month_dataset import MONTH_TABLES
from .bulk_month_runner import month_lock
from .config import within_root
from .lake import Lake, json_new, sha256, utc_now
from .research_storage import attach_monthly_views, write_monthly_snapshot
from .market_period import month_period


def month_schema(plan=None):
    return 'month_core' if (plan or {}).get('campaign','').startswith('market_') else 'june_core'


def month_tag(plan=None):
    return 'month_candidate' if month_schema(plan)=='month_core' else 'june_candidate'


def month_core_root(settings, plan=None):
    campaign = month_campaign(plan)
    suffix = 'june_market_202306' if campaign == MONTH_CAMPAIGN else campaign
    return within_root(settings.core, 'bulk_candidate/' + suffix)


def publish_month_candidate(settings, tables, report, *, before_commit=None):
    if (report.get('structural_pass') is not True or report.get('execution_complete') is not True or
            report.get('research_ready') is not False or set(tables) != set(MONTH_TABLES)):
        raise ValueError('六月完整性/质量/独立核验门未通过，禁止发布')
    if report.get('pool_review') and read_pool_review(settings,report['pool_review'],period=report['period'])['confirmed_omitted_security_days']:
        raise ValueError('已确认历史池遗漏，禁止完整性发布')
    if any(t.research_ready.ne(False).any() for t in tables.values()):
        raise ValueError('只接受候选数据')
    period=month_period(report['period']).replace('-','')
    if any(set(t.trade_date.dt.strftime('%Y%m')) - {period} for t in tables.values()):
        raise ValueError('六月候选输出越界')
    keys = ['stock_code','trade_date']
    expected = pd.MultiIndex.from_frame(tables['universe'][keys])
    if len(expected) != report['expected_security_days'] or expected.has_duplicates:
        raise ValueError('候选分母与质量报告不符')
    for name in ('daily_prices','adjusted_close','status_daily','window_status'):
        actual = pd.MultiIndex.from_frame(tables[name][keys])
        if actual.has_duplicates or len(actual) != len(expected) or not expected.isin(actual).all():
            raise ValueError('发布表与历史分母存在缺口或重复')
    root = month_core_root(settings,report)
    with month_lock(settings,report):
        snapshot = write_monthly_snapshot(settings, tables, report['inputs'], root=root,
                    allowed_tables=MONTH_TABLES, policy_version=report.get('policy_version',MONTH_POLICY), acquire_lock=False)
        publication = fingerprint({'snapshot': snapshot['fingerprint'], 'quality': report, 'policy': report.get('policy_version',MONTH_POLICY)})
        prefix='market_month_quality_' if month_schema(report)=='month_core' else 'june_month_quality_'
        quality_path = settings.reports / (prefix + publication + '.json')
        if quality_path.exists():
            if json.loads(quality_path.read_text(encoding='utf-8')) != report:
                raise ValueError('六月质量报告指纹冲突')
        else:
            json_new(quality_path, report)
        with Lake(month_settings(settings,report)) as lake:
            con = lake.con
            con.execute('CREATE TABLE IF NOT EXISTS month_publications(publication_id VARCHAR PRIMARY KEY,created_at VARCHAR,manifest_path VARCHAR,manifest_sha256 VARCHAR,quality_path VARCHAR,quality_sha256 VARCHAR)')
            con.execute('CREATE TABLE IF NOT EXISTS current_month(tag VARCHAR PRIMARY KEY,publication_id VARCHAR)')
            prior = con.execute('SELECT 1 FROM month_publications WHERE publication_id=?', [publication]).fetchone()
            con.execute('BEGIN')
            try:
                attach_monthly_views(con, root, snapshot['manifest'], table_names=MONTH_TABLES, schema=month_schema(report))
                if before_commit:
                    before_commit()
                con.execute('INSERT INTO month_publications VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                    [publication, utc_now(), lake.relative(Path(snapshot['manifest'])), sha256(snapshot['manifest']),
                     lake.relative(quality_path), sha256(quality_path)])
                con.execute("INSERT INTO current_month VALUES (?,?) ON CONFLICT(tag) DO UPDATE SET publication_id=excluded.publication_id", [month_tag(report),publication])
                con.execute('COMMIT')
            except BaseException:
                con.execute('ROLLBACK')
                raise
    return {'publication_id': publication, 'snapshot': snapshot, 'new_publication': not bool(prior),
            'quality_report': str(quality_path), 'research_ready': False}


def query_month_candidate(settings, sql, publication_id=None, *, plan=None):
    statements = duckdb.extract_statements(sql)
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise ValueError('只接受一个SELECT')
    path = month_settings(settings,plan).catalog
    if not path.is_file():
        raise ValueError('六月候选尚未发布')
    with duckdb.connect(str(path), read_only=True) as con:
        if not con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name='month_publications'").fetchone()[0]:
            raise ValueError('六月候选尚未发布')
        columns = 'manifest_path,manifest_sha256,quality_path,quality_sha256'
        row = (con.execute('SELECT '+columns+' FROM month_publications WHERE publication_id=?', [publication_id]).fetchone()
               if publication_id else con.execute('SELECT '+columns+" FROM month_publications JOIN current_month USING(publication_id) WHERE tag=?",[month_tag(plan)]).fetchone())
    if not row:
        raise ValueError('没有所选六月候选发布')
    manifest = within_root(settings.warehouse, row[0])
    quality = within_root(settings.warehouse, row[2])
    if sha256(manifest) != row[1] or sha256(quality) != row[3]:
        raise ValueError('六月候选清单或质量报告哈希不符')
    with duckdb.connect() as con:
        attach_monthly_views(con, month_core_root(settings,plan), manifest, table_names=MONTH_TABLES, schema=month_schema(plan))
        return con.execute(sql).fetchdf()
