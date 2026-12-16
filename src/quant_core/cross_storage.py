"""显式Core版本→跨月Mart；复用内容寻址Parquet，不改任何输入发布。"""
import json
from pathlib import Path

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .bulk_month import month_settings
from .bulk_month_dataset import MONTH_TABLES
from .bulk_month_storage import month_core_root
from .config import within_root
from .cross_month import POLICY,IDENTITY_POLICY,build_cross_month
from .return_identity import load_identity_evidence
from .cross_bridge import require_bridge
from .lake import Lake
from .infra.hashing import sha256
from .infra.artifacts import utc_now
from .infra.database import catalog_connection
from .locking import exclusive_file_lock
from .infra.artifacts import immutable_report, read_json_reference
from .market_period import market_days
from .research_storage import attach_monthly_views,write_monthly_snapshot


def core_reference(settings,plan,publication_id):
    if not publication_id:raise ValueError('必须显式选择Core publication_id')
    catalog=month_settings(settings,plan).catalog
    with duckdb.connect(str(catalog),read_only=True) as con:
        row=con.execute('SELECT manifest_path,manifest_sha256,quality_path,quality_sha256 FROM month_publications WHERE publication_id=?',[publication_id]).fetchone()
    if not row:raise ValueError('没有这个Core版本')
    ref={'period':plan['period'],'publication_id':publication_id,'catalog':catalog.relative_to(settings.warehouse).as_posix(),
        'root':month_core_root(settings,plan).relative_to(settings.warehouse).as_posix(),
        'manifest':{'path':row[0],'sha256':row[1]},'quality':{'path':row[2],'sha256':row[3]}}
    read_core_reference(settings,ref)
    return ref


def read_core_reference(settings,reference):
    quality=read_json_reference(settings,reference['quality'])
    manifest=read_json_reference(settings,reference['manifest'])
    if (quality.get('structural_pass') is not True or quality.get('execution_complete') is not True or
        quality.get('research_ready') is not False or quality['period']!=reference['period'] or
        manifest.get('research_ready') is not False):raise ValueError('Core未通过候选质量门或范围不符')
    if quality.get('confirmed_pool_omitted_security_days'):raise ValueError('Core存在已确认历史分母遗漏')
    root=within_root(settings.warehouse,reference['root'])
    if not root.is_relative_to(settings.core):raise ValueError('Core根越界')
    path=within_root(settings.warehouse,reference['manifest']['path'])
    if not path.is_relative_to(root):raise ValueError('Core manifest越界')
    with duckdb.connect() as con:
        attach_monthly_views(con,root,path,table_names=MONTH_TABLES,schema='selected_core')
        tables={name:con.execute('SELECT * FROM selected_core.'+name).fetchdf() for name in
                ('daily_prices','adjusted_close','status_daily','universe')}
    if any(set(t.trade_date.dt.strftime('%Y-%m'))!={reference['period']} for t in tables.values()):
        raise ValueError('Core分区混入其他月')
    if any(t.research_ready.ne(False).any() for t in tables.values()):raise ValueError('必须保持候选状态')
    return tables,quality


def build_selected_mart(settings,references,calendar,*,target_period,bridge_reference=None,identity_resolution_references=None):
    if len({r['period'] for r in references})!=len(references):raise ValueError('同月重复选择Core版本')
    groups={name:[] for name in ('daily_prices','adjusted_close','status_daily','universe')}
    listed={};delisted={};contracts=[];identity_sources=[]
    for reference in references:
        tables,quality=read_core_reference(settings,reference)
        if set(tables['universe'].trade_date)!=set(market_days(calendar,reference['period'])):
            raise ValueError('所选Core与跨月市场日历不一致')
        contracts.append(quality['unit_contract'])
        identity_ref=quality.get('source',{}).get('identity_resolution')
        if identity_ref and identity_ref not in identity_sources:identity_sources.append(identity_ref)
        for name,frame in tables.items():groups[name].append(frame)
        for fact in quality.get('known_later_delisted_coverage',[]):
            delisted[fact['stock_code']]=fact['known_delisting_date']
        if quality.get('pool_review'):
            review=read_json_reference(settings,quality['pool_review'])
            for fact in review.get('facts_used',[]):
                if fact['kind']=='listed':listed[fact['stock_code']]=fact['date']
                if fact['kind']=='delisted':delisted[fact['stock_code']]=fact['date']
        if quality.get('lifecycle_addendum'):
            additional=read_json_reference(settings,quality['lifecycle_addendum'])
            for fact in additional.get('facts_used',[]):
                if fact['kind']=='listed':listed[fact['stock_code']]=fact['date']
                if fact['kind']=='delisted':delisted[fact['stock_code']]=fact['date']
    if any(c!=contracts[0] for c in contracts[1:]):raise ValueError('跨月单位契约版本不同，不能静默拼接')
    combined={name:pd.concat(parts,ignore_index=True) for name,parts in groups.items()}
    target=combined['universe'].loc[combined['universe'].trade_date.dt.strftime('%Y-%m').eq(target_period)]
    verification={'source_versions':references,'target_period':target_period,
        'calendar_version':fingerprint(pd.DatetimeIndex(calendar).strftime('%Y%m%d').tolist()),
        'market_calendar':pd.DatetimeIndex(calendar).strftime('%Y%m%d').tolist(),
        'bridge_target_symbols':sorted(set(target.stock_code)), 'adjustment_bridge_reference':bridge_reference}
    require_bridge(settings,verification)
    identity=load_identity_evidence(settings,identity_sources if identity_resolution_references is None else identity_resolution_references)
    frame,report=build_cross_month(combined,calendar,target_period=target_period,
        source_versions=references,listed=listed,delisted=delisted,identity_evidence=identity)
    report.update({k:v for k,v in verification.items() if k not in ('source_versions','target_period')})
    report['cross_vintage_adjustment_verification']='PASS' if len(references)>1 else 'UNVERIFIED_NO_INDEPENDENT_OVERLAP_BRIDGE'
    return frame,report


def publish_cross_month(settings,frame,report,*,before_commit=None,backup_before_update=False):
    if report.get('structural_pass') is not True or report.get('research_ready') is not False:
        raise ValueError('Mart结构未通过或候选标记不符')
    if report.get('policy_version') not in (POLICY,IDENTITY_POLICY):raise ValueError('未知动量政策')
    if report.get('policy_version')==IDENTITY_POLICY and (not report.get('return_identity_evidence') or
            'security_id' not in frame or frame.duplicated(['security_id','trade_date']).any()):
        raise ValueError('稳定身份动量证据或唯一性不符')
    period=report['target_period'].replace('-','')
    if (len(frame)!=report['rows'] or frame.duplicated(['stock_code','trade_date']).any() or
        set(frame.trade_date.dt.strftime('%Y%m'))!={period} or frame.research_ready.ne(False).any()):
        raise ValueError('Mart业务键、范围或研究标记不符')
    if len(report['source_versions'])>1 and set(report.get('bridge_target_symbols',[]))!=set(frame.stock_code):
        raise ValueError('Mart与后复权核验证券范围不符')
    require_bridge(settings,report)
    root=within_root(settings.mart,'candidate/cross_month_'+period)
    catalog=within_root(settings.state,'cross_month_'+period+'.duckdb')
    backup=None
    with exclusive_file_lock(settings.state/('cross_month_'+period+'.lock')):
        if backup_before_update and catalog.is_file():
            import shutil
            from .infra.artifacts import file_reference
            digest=sha256(catalog)
            destination=within_root(settings.warehouse,'backups/'+catalog.stem+'_'+digest+'.duckdb')
            destination.parent.mkdir(parents=True,exist_ok=True)
            if not destination.exists():
                with catalog.open('rb') as source,destination.open('xb') as target:shutil.copyfileobj(source,target)
            if sha256(destination)!=digest:raise ValueError('旧Mart catalog备份哈希不符')
            with duckdb.connect(str(destination),read_only=True) as saved:saved.execute('SELECT count(*) FROM duckdb_tables()').fetchone()
            backup=file_reference(settings,destination)
        snapshot=write_monthly_snapshot(settings,{'dataset':frame},report['source_versions'],root=root,
            allowed_tables=('dataset',),policy_version=report['policy_version'],acquire_lock=False)
        identifier=fingerprint({'snapshot':snapshot['fingerprint'],'quality':report})
        quality_path=immutable_report(settings,'cross_month_quality',report)
        with catalog_connection(catalog, read_only=False) as con:
            con.execute('CREATE TABLE IF NOT EXISTS mart_publications(publication_id VARCHAR PRIMARY KEY,created_at VARCHAR,manifest_path VARCHAR,manifest_sha256 VARCHAR,quality_path VARCHAR,quality_sha256 VARCHAR)')
            con.execute('CREATE TABLE IF NOT EXISTS current_mart(tag VARCHAR PRIMARY KEY,publication_id VARCHAR)')
            exists=con.execute('SELECT 1 FROM mart_publications WHERE publication_id=?',[identifier]).fetchone()
            con.execute('BEGIN')
            try:
                attach_monthly_views(con,root,snapshot['manifest'],table_names=('dataset',),schema='cross_mart')
                if before_commit:before_commit()
                con.execute('INSERT INTO mart_publications VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                    [identifier,utc_now(),str(Path(snapshot['manifest']).relative_to(settings.warehouse)),sha256(snapshot['manifest']),
                     str(quality_path.relative_to(settings.warehouse)),sha256(quality_path)])
                con.execute("INSERT INTO current_mart VALUES ('candidate',?) ON CONFLICT(tag) DO UPDATE SET publication_id=excluded.publication_id",[identifier])
                con.execute('COMMIT')
            except BaseException:con.execute('ROLLBACK');raise
    return {'publication_id':identifier,'snapshot':snapshot,'new_publication':not bool(exists),
            'quality_report':str(quality_path),'research_ready':False,'catalog_backup':backup}


def query_cross_month(settings,period,sql,*,publication_id):
    from .market_period import month_period
    compact=month_period(period).replace('-','')
    statements=duckdb.extract_statements(sql)
    if len(statements)!=1 or statements[0].type!=duckdb.StatementType.SELECT:raise ValueError('只接受单条SELECT')
    catalog=within_root(settings.state,'cross_month_'+compact+'.duckdb')
    with duckdb.connect(str(catalog),read_only=True) as con:
        row=con.execute('SELECT manifest_path,manifest_sha256,quality_path,quality_sha256 FROM mart_publications WHERE publication_id=?',[publication_id]).fetchone()
    if not row:raise ValueError('没有显式选定的Mart版本')
    read_json_reference(settings,{'path':row[0],'sha256':row[1]});read_json_reference(settings,{'path':row[2],'sha256':row[3]})
    with duckdb.connect() as con:
        attach_monthly_views(con,within_root(settings.mart,'candidate/cross_month_'+compact),within_root(settings.warehouse,row[0]),
                             table_names=('dataset',),schema='cross_mart')
        return con.execute(sql).fetchdf()
