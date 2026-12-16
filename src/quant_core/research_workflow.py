"""Private, versioned research proposals and idempotent local diagnostic jobs."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlparse
from uuid import uuid4

from .infra.hashing import fingerprint
from .experiment_plan import exact_keys
from .factor_registry import FACTOR_IDS, FINANCIAL_FACTORS
from .locking import exclusive_file_lock
from .published_experiments import research_sources

EVALUATIONS = ('single_factor', 'model_increment', 'portfolio')
PROPOSAL_KEYS = ('schema_version', 'question', 'hypothesis', 'mechanism', 'horizon', 'origin',
                 'sources', 'data_requirements', 'factor_ids', 'evaluations', 'evidence', 'next_step')


def now():
    return datetime.now(timezone.utc).isoformat()


def text(value, name, limit=4000, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise ValueError(name+'须为有界文字')
    return value


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch('[a-z][a-z0-9_]{0,63}', value):
        raise ValueError('因子标识只接受小写字母、数字和下划线')
    return value


def validate_proposal(value):
    exact_keys(value, PROPOSAL_KEYS, '研究提案')
    if type(value['schema_version']) is not int or value['schema_version'] != 1:
        raise ValueError('研究提案schema不支持')
    for key in ('question', 'hypothesis', 'mechanism', 'next_step'):
        text(value[key], key, empty=key == 'next_step')
    if type(value['horizon']) is not int or not 1 <= value['horizon'] <= 252:
        raise ValueError('预测周期须为1至252个市场日')
    if value['origin'] not in ('user', 'codex', 'structured_proposal'):
        raise ValueError('来源只接受用户、Codex或结构化提案；不声明真实LLM调用')
    for key in ('data_requirements', 'factor_ids', 'evaluations', 'sources', 'evidence'):
        if not isinstance(value[key], list) or len(value[key]) > 20:
            raise ValueError(key+'须为不超过20项的列表')
    for item in value['data_requirements']:
        text(item, '数据需求', 500)
    for item in value['factor_ids']:
        identifier(item)
    if not value['factor_ids'] or len(set(value['factor_ids'])) != len(value['factor_ids']):
        raise ValueError('因子不能为空或重复')
    if not value['evaluations'] or any(item not in EVALUATIONS for item in value['evaluations']):
        raise ValueError('评价类型不支持')
    for source in value['sources']:
        exact_keys(source, ('title', 'url', 'content_ref', 'published_at', 'supported_claim', 'extra_inference'), '资料')
        for key in ('title', 'supported_claim', 'extra_inference'):
            text(source[key], key, empty=key != 'title')
        if source['url'] is not None:
            parsed = urlparse(text(source['url'], '资料链接', 2000))
            if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.password:
                raise ValueError('资料链接只接受无账号信息的HTTP(S)地址；程序不会自动抓取')
        if source['content_ref'] is not None:
            text(source['content_ref'], '本地内容引用', 500)  # inert reference, never opened/executed
        if source['published_at'] is not None:
            stamp = datetime.fromisoformat(text(source['published_at'], '公开时间', 64))
            if stamp.tzinfo is None:
                raise ValueError('公开时间须含时区，未知填NULL')
    sources = research_sources()
    for link in value['evidence']:
        exact_keys(link, ('source_id', 'type'), '证据关联')
        if link['source_id'] not in sources or link['type'] not in ('model_increment', 'portfolio'):
            raise ValueError('仅接受已登记的模型/组合证据；不能伪装单因子评价')
    return value


def import_payload(value):
    if isinstance(value, dict) and value.get('kind') == 'research_proposal_export_v1':
        exact_keys(value, ('kind', 'proposal', 'original_record'), '提案导出')
        proposal=validate_proposal(value['proposal'])
        meta=value['original_record']
        if not isinstance(meta,dict) or not isinstance(meta.get('evidence'),list):
            raise ValueError('导出记录缺少原证据版本')
        sources=research_sources()
        expected=[dict(**link,reference=sources[link['source_id']]['comparison']) for link in proposal['evidence']]
        if expected != meta['evidence']:
            raise ValueError('导出提案与当前登记的证据版本不一致，不自动改绑')
        # The originating ID/time is informational only. Import always creates a new record.
        return proposal
    return validate_proposal(value)


class WorkflowStore:
    def __init__(self, project, data_root, folder=None):
        from .config import workbench_dir
        base, data = Path(project).resolve(), Path(data_root).resolve()
        root = workbench_dir(base) if folder is None else base / folder
        if (root.resolve() != root or (folder is not None and not root.is_relative_to(base))
                or base.is_relative_to(root) or root.is_relative_to(data) or data.is_relative_to(root)):
            raise ValueError('研究工作区须独立于行情数据根')
        self.root, self.path = root, root/'workspace.sqlite3'

    @contextmanager
    def connection(self):
        if self.root.resolve() != self.root or self.path.resolve() != self.path:
            raise ValueError('研究工作区路径异常')
        self.root.mkdir(parents=True,exist_ok=True)
        if self.path.exists() and self.path.stat().st_nlink != 1:
            raise ValueError('研究工作区文件异常')
        con = sqlite3.connect(self.path, timeout=5)
        con.row_factory = sqlite3.Row
        try:
            with con:
                con.execute('''CREATE TABLE IF NOT EXISTS research_versions (
                    research_id TEXT, version INTEGER, created_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
                    payload TEXT NOT NULL, PRIMARY KEY(research_id,version))''')
                con.execute('''CREATE TABLE IF NOT EXISTS proposed_factors (
                    factor_id TEXT PRIMARY KEY, payload TEXT NOT NULL)''')
                con.execute('''CREATE TABLE IF NOT EXISTS diagnostic_jobs (
                    job_id TEXT PRIMARY KEY, request_hash TEXT UNIQUE NOT NULL, research_id TEXT NOT NULL,
                    state TEXT NOT NULL, stage TEXT NOT NULL, request TEXT NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, owner_pid INTEGER, result TEXT, reason TEXT)''')
                yield con
        finally:
            con.close()

    def save(self, proposal, research_id=None, expected_version=None):
        proposal = validate_proposal(proposal)
        with self.connection() as con:
            con.execute('BEGIN IMMEDIATE')
            stamp = now()
            old = con.execute('SELECT * FROM research_versions WHERE research_id=? ORDER BY version DESC LIMIT 1',
                              (research_id,)).fetchone() if research_id else None
            if research_id and (old is None or old['version'] != expected_version):
                raise ValueError('研究记录版本已变化，请刷新后再保存')
            version = old['version']+1 if old else 1
            research_id = research_id or uuid4().hex
            created = old['created_at'] if old else stamp
            refs = research_sources()
            record = dict(proposal=proposal, classification='historical_backfill' if proposal['evidence'] else 'proposal_not_preregistered',
                imported_at=stamp, source_imported_at=[stamp for _ in proposal['sources']],
                evidence=[dict(**link, reference=refs[link['source_id']]['comparison'], linked_at=stamp)
                          for link in proposal['evidence']], llm_service_called=False)
            con.execute('INSERT INTO research_versions VALUES (?,?,?,?,?)',
                        (research_id, version, created, stamp, json.dumps(record, ensure_ascii=False, allow_nan=False)))
        return research_id

    def tasks(self):
        with self.connection() as con:
            rows = con.execute('''SELECT * FROM research_versions r WHERE version=(
                SELECT max(version) FROM research_versions WHERE research_id=r.research_id) ORDER BY recorded_at DESC''').fetchall()
        return [dict(row) | json.loads(row['payload']) for row in rows]

    def task(self, research_id, version=None):
        with self.connection() as con:
            sql = 'SELECT * FROM research_versions WHERE research_id=?'
            params = [research_id]
            if version is not None:
                sql += ' AND version=?'; params.append(version)
            row = con.execute(sql+' ORDER BY version DESC LIMIT 1', params).fetchone()
        if row is None:
            raise ValueError('研究记录不存在')
        return dict(row) | json.loads(row['payload'])

    def export(self, research_id):
        row = self.task(research_id)
        metadata={k:row[k] for k in ('research_id','version','created_at','recorded_at','classification')}
        metadata['evidence']=[{k:link[k] for k in ('source_id','type','reference')} for link in row['evidence']]
        return dict(kind='research_proposal_export_v1', proposal=row['proposal'],
                    original_record=metadata)

    def propose_factor(self, record):
        exact_keys(record, ('factor_id', 'name', 'formula', 'data_requirements'), '待审核因子')
        identifier(record['factor_id'])
        if record['factor_id'] in FACTOR_IDS or record['factor_id'] in FINANCIAL_FACTORS:
            raise ValueError('不能覆盖已审核公式')
        for key in ('name', 'formula', 'data_requirements'):
            text(record[key], key)
        payload = record | dict(version=1, registered_at=now(), data_status='待审核/数据不足',
            execution_status='blocked', reason='未接通已审核实现与数据，登记不授予计算或训练资格')
        with self.connection() as con:
            con.execute('INSERT INTO proposed_factors VALUES (?,?)',
                        (record['factor_id'], json.dumps(payload, ensure_ascii=False)))

    def factors(self):
        with self.connection() as con:
            return [json.loads(r[0]) for r in con.execute('SELECT payload FROM proposed_factors ORDER BY factor_id')]

    @contextmanager
    def runner(self):
        path = self.root/'diagnostic.runner.lock'
        if path.resolve() != path or (path.exists() and path.stat().st_nlink != 1):
            raise ValueError('诊断锁文件路径异常')
        try:
            with exclusive_file_lock(path):
                # The OS released the previous owner's lock. Retain orphan jobs as failures;
                # only a new explicit action reaches this point, never a view/refresh.
                with self.connection() as con:
                    con.execute("UPDATE diagnostic_jobs SET state='failed',stage='执行已中断',reason='原执行者未完成发布',updated_at=? WHERE state IN ('queued','running')", (now(),))
                yield
        except RuntimeError as error:
            if str(error) == '另一个写入进程持有此锁':
                raise ValueError('本机已有诊断运行，请查看进度；不会重复启动') from None
            raise

    def diagnostic_dir(self, job_id):
        if not isinstance(job_id,str) or not re.fullmatch('[0-9a-f]{32}',job_id):
            raise ValueError('诊断标识无效')
        directory = self.root/'diagnostics'/job_id
        if directory.resolve() != directory:
            raise ValueError('诊断目录不得经过链接或离开私人工作区')
        return directory

    def queue(self, research_id, request):
        task = self.task(research_id)
        request = dict(request, research_id=research_id, research_version=task['version'])
        digest, stamp = fingerprint(request), now()
        with self.connection() as con:
            con.execute('BEGIN IMMEDIATE')
            old = con.execute('SELECT job_id FROM diagnostic_jobs WHERE request_hash=?', (digest,)).fetchone()
            if old:
                return old[0], False
            if con.execute("SELECT 1 FROM diagnostic_jobs WHERE state IN ('queued','running')").fetchone():
                raise ValueError('本机已有诊断排队或运行，请查看当前阶段；不会并行重复启动')
            job_id = uuid4().hex
            con.execute('INSERT INTO diagnostic_jobs VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (job_id,digest,research_id,'queued','等待校验',json.dumps(request),stamp,stamp,os.getpid(),None,None))
        return job_id, True

    def update_job(self, job_id, state, stage, *, result=None, reason=None):
        if state not in ('running','complete','failed','blocked'):
            raise ValueError('诊断状态无效')
        if (state == 'complete') != bool(result) or (state in ('failed','blocked') and not reason):
            raise ValueError('诊断状态、发布引用或原因不匹配')
        with self.connection() as con:
            old = con.execute('SELECT state FROM diagnostic_jobs WHERE job_id=?', (job_id,)).fetchone()
            if old is None or old[0] not in ('queued','running'):
                raise ValueError('终态任务不可覆盖')
            con.execute('UPDATE diagnostic_jobs SET state=?,stage=?,updated_at=?,result=?,reason=? WHERE job_id=?',
                        (state,stage,now(),json.dumps(result) if result else None,reason,job_id))

    def jobs(self, research_id=None):
        with self.connection() as con:
            rows = con.execute('SELECT * FROM diagnostic_jobs'+(' WHERE research_id=?' if research_id else '')+
                               ' ORDER BY created_at DESC', (research_id,) if research_id else ()).fetchall()
        return [dict(row) | dict(request=json.loads(row['request']), result=json.loads(row['result']) if row['result'] else None)
                for row in rows]
