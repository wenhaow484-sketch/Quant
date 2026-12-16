"""Personal task state and preferences. Formal receipts belong to the warehouse."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from uuid import uuid4

from .config import PROJECT_ROOT, within_root, workbench_dir
from .lab_spec import ARCHIVES, title, variants
from .lab_studies import Studies, ensure_studies, exists, roots
from .infra.artifacts import json_new
from .infra.artifacts import file_reference
from .infra.publication import PublicationReader
from .published_experiments import research_sources


def encoded(obj):
    return json.dumps(obj,ensure_ascii=False,sort_keys=True,allow_nan=False,separators=(',',':'))


def digest(obj):
    return hashlib.sha256(encoded(obj).encode()).hexdigest()


def source_pins(factors=()):
    pins = dict(price=research_sources(),finance={key:json.loads((PROJECT_ROOT/'config'/name).read_text(encoding='utf8'))
        for key,name in [('v9','ml_complete_release_v9.json'),('target_recovery_v1','target_recovery_release_v1.json')]},
        benchmark=json.loads((PROJECT_ROOT/'docs/research_reference_summary.json').read_text(encoding='utf8'))['dataset'])
    from .lab_market_formulas import TRAINING_FORMULAS, catalog
    if set(factors).intersection(TRAINING_FORMULAS):
        published = catalog()
        selected = {key:published['factors'][key] for key in factors if key in published['factors']}
        if selected:
            pins['market_formulas'] = dict(market=published['market'], factors=selected)
    return pins


def now():
    return datetime.now(timezone.utc).isoformat()


class LabStore(Studies):
    def __init__(self,settings):
        self.settings=settings
        self.workspace=workbench_dir(PROJECT_ROOT)
        self.db=self.workspace/'workspace.sqlite3'
        self.output=within_root(settings.warehouse,'models/research_lab_v1')

    @contextmanager
    def connection(self,write=False):
        if self.workspace.resolve()!=self.workspace or self.db.resolve()!=self.db or (self.db.exists() and self.db.stat().st_nlink!=1):
            raise ValueError('用户工作区路径异常')
        if write:
            self.workspace.mkdir(parents=True,exist_ok=True)
        if not write and not self.db.exists():
            yield None
            return
        con=sqlite3.connect(self.db if write else self.db.as_uri()+'?mode=ro',uri=not write,timeout=15)
        con.row_factory=sqlite3.Row
        con.execute('PRAGMA foreign_keys=ON')
        try:
            with con:
                if write:
                    ensure_studies(con,self.db)
                elif not con.execute("SELECT 1 FROM sqlite_master WHERE name='lab_runs'").fetchone():
                    yield None
                    return
                yield con
        finally:
            con.close()

    def list(self, study=None):
        with self.connection() as c:
            if c is None:
                return []
            if exists(c,'lab_memberships'):
                sql='SELECT r.*,m.study_id FROM lab_runs r JOIN lab_memberships m ON r.id=m.run_id'
                rows=c.execute(sql+(' WHERE m.study_id=?' if study else '')+' ORDER BY r.created DESC',
                               (study,) if study else ()).fetchall()
            else:
                rows=c.execute('SELECT * FROM lab_runs ORDER BY created DESC').fetchall()
                family=roots(rows)
                rows=[dict(r,study_id=family[r['id']]) for r in rows if not study or family[r['id']]==study]
        return [dict(r)|{'spec':json.loads(r['spec']),'published':json.loads(r['published']) if r['published'] else None} for r in rows]

    def get(self,key):
        if not re.fullmatch('[0-9a-f]{32}',key):
            raise ValueError('实验编号无效')
        with self.connection() as c:
            r=c.execute('SELECT * FROM lab_runs WHERE id=?',(key,)).fetchone() if c is not None else None
        if r is None:
            raise ValueError('未找到实验')
        return dict(r)|{k:json.loads(r[k]) if r[k] else None for k in ('spec','pins','published')}

    def input_pins(self, spec, *, mining_release=None):
        if spec['mode'] != 'replay':
            pins = source_pins(spec['factors'])
            selected = [f for f in spec['factors'] if f.startswith('mine_')]
            if selected:
                from .mining_catalog import containing
                ref,_ = containing(self.settings,selected,mining_release)
                pins['factor_mining'] = dict(release=ref,factors=selected)
            return pins
        pins = source_pins()
        if spec['source'].startswith('local/'):
            _, run_id, _ = spec['source'].split('/')
            try:
                source = self.get(run_id)["pins"]
            except (ValueError,sqlite3.DatabaseError):
                # Personal folders may have been reset since publication.
                source = self.result(run_id)["sources"]
            if 'market_formulas' in source:
                pins['market_formulas'] = source['market_formulas']
            if 'factor_mining' in source:
                pins['factor_mining'] = source['factor_mining']
        return pins

    def register(self,spec,token,*,draft=False,parent=None,study=None,mining_release=None):
        variants(spec)
        pins=self.input_pins(spec,mining_release=mining_release) if mining_release else self.input_pins(spec)
        return self._enqueue(spec,token,pins,draft=draft,parent=parent,study=study)

    def _enqueue(self,spec,token,pins,*,draft=False,parent=None,study=None):
        variants(spec)
        if not re.fullmatch('[0-9a-f]{32}',token):
            raise ValueError('请求编号无效')
        if parent:
            self.get(parent)
        key=uuid4().hex
        with self.connection(True) as c:
            if study and not c.execute('SELECT 1 FROM lab_studies WHERE id=?',(study,)).fetchone():
                raise ValueError('实验不存在')
            c.execute('INSERT OR IGNORE INTO lab_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (key,token,title(spec['name']),title(spec['model_name']),encoded(spec),encoded(pins),
                 'draft' if draft else 'queued','已保存草稿' if draft else '等待执行',None,parent,now(),None))
            row=c.execute('SELECT id,spec FROM lab_runs WHERE token=?',(token,)).fetchone()
            if row['spec']!=encoded(spec):
                raise ValueError('提交编号对应不同的参数')
            if row['id']==key:
                if study is None and parent:
                    study=c.execute('SELECT study_id FROM lab_memberships WHERE run_id=?',(parent,)).fetchone()[0]
                if study is None:
                    study=key
                    c.execute("INSERT INTO lab_studies VALUES(?,?,?,'mine')",(study,title(spec['name']),now()))
                c.execute('INSERT INTO lab_memberships VALUES(?,?)',(key,study))
            elif study and c.execute('SELECT study_id FROM lab_memberships WHERE run_id=?',(row['id'],)).fetchone()[0]!=study:
                raise ValueError('提交编号已用于其他实验')
        return row['id'],row['id']==key

    def set_state(self,key,state,progress,ref=None,pid=None):
        with self.connection(True) as c:
            c.execute("UPDATE lab_runs SET state=?,progress=?,published=?,pid=? WHERE id=? "
                      "AND state NOT IN ('complete','cancelled','failed')",
                (state,str(progress)[:500],encoded(ref) if ref else None,pid,key))

    def rename(self,key,name,model=None):
        self.get(key)
        name = title(name)
        model = title(model) if model is not None else None
        with self.connection(True) as c:
            c.execute('UPDATE lab_runs SET name=?,model_name=coalesce(?,model_name) WHERE id=?',(name,model,key))

    def model_name(self,model_id,default):
        if model_id.rsplit(':',1)[-1] in ARCHIVES:
            return default
        with self.connection() as c:
            row=c.execute('SELECT name FROM lab_names WHERE model_id=?',(model_id,)).fetchone() if exists(c,'lab_names') else None
        return row[0] if row else default

    def rename_model(self,model_id,name):
        if model_id.rsplit(':',1)[-1] in ARCHIVES:
            raise ValueError('内置冻结模型保留原名')
        with self.connection(True) as c:
            c.execute('INSERT OR REPLACE INTO lab_names VALUES(?,?)',(model_id,title(name)))

    def account_names(self):
        """Read optional local labels in one query; opening an old workspace is read-only."""
        with self.connection() as c:
            if not exists(c, 'lab_account_names'):
                return {}
            return {f'local/{run}/{case}': name for run, case, name in
                    c.execute('SELECT run_id, case_index, name FROM lab_account_names')}

    def rename_account(self, run_id, case_index, name):
        name = title(name)
        record = self.result(run_id)
        if (record['spec']['mode'] not in ('train', 'replay') or type(case_index) is not int
                or not 0 <= case_index < len(record['results']) or 'account' not in record['results'][case_index]):
            raise ValueError('未找到这次运行中的回测账户')
        with self.connection(True) as c:
            if not c.in_transaction:
                c.execute('BEGIN IMMEDIATE')
            # Only the first explicit account rename needs a table; no backfill of old publications.
            c.execute('''CREATE TABLE IF NOT EXISTS lab_account_names(
                run_id TEXT NOT NULL REFERENCES lab_runs(id), case_index INTEGER NOT NULL CHECK(case_index>=0),
                name TEXT NOT NULL, PRIMARY KEY(run_id,case_index))''')
            c.execute('''INSERT INTO lab_account_names(run_id,case_index,name) VALUES(?,?,?)
                         ON CONFLICT(run_id,case_index) DO UPDATE SET name=excluded.name''', (run_id,case_index,name))

    def result(self,key):
        from .experiments.catalog import accepted, load_lab
        try:
            row=self.get(key)
        except (ValueError,sqlite3.DatabaseError) as error:
            try:
                return load_lab(self.settings,key)
            except FileNotFoundError:
                raise error from None
        if row['state']!='complete' or not row['published']:
            raise ValueError('实验尚未完成发布')
        try:
            if accepted(self.settings,"lab",key)!=row["published"]:
                raise ValueError("个人索引和正式发布不符")
        except FileNotFoundError:
            pass  # Pre-registry publications can still be migrated.
        reader=PublicationReader(self.settings)
        obj=reader.json(row['published'])
        if obj['id']!=key or obj['spec']!=row['spec'] or obj['sources']!=row['pins']:
            raise ValueError('发布清单与提交记录不符')
        if 'window_index' in obj:
            reader.json(obj['window_index'])
        return obj

    def model_name_for_copy(self,row):
        if row['state']=='complete' and row['spec']['mode']=='train':
            models={r['prediction']['id']:r['prediction']['name'] for r in self.result(row['id'])['results']}
            if len(models)==1:
                model_id,name=next(iter(models.items()))
                return self.model_name(model_id,name)
        return row['model_name']

    def launch(self,key):
        row=self.get(key)
        if row['state']!='queued':
            return
        folder=PROJECT_ROOT/'.tmp'/'research-lab-venv'
        python=Path(os.environ.get('QUANT_LAB_PYTHON',folder/('Scripts/python.exe' if os.name=='nt' else 'bin/python')))
        try:
            if not python.is_file():
                raise ValueError('请先按环境说明配置研究解释器 QUANT_LAB_PYTHON')
            # No command text or user names are interpreted by a shell.
            from .lab_tasks import log_path
            log=log_path(self,key)
            log.parent.mkdir(parents=True,exist_ok=True)
            from .experiments.worker import worker_environment
            with log.open('ab') as handle:
                proc=subprocess.Popen([str(python),'-B','-u',str(PROJECT_ROOT/'scripts/research_lab.py'),'worker',key,'--write'],
                    cwd=PROJECT_ROOT,stdin=subprocess.DEVNULL,stdout=handle,stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),start_new_session=os.name!='nt',
                    env=worker_environment(self.settings,self.workspace))
            with self.connection(True) as c:
                c.execute("UPDATE lab_runs SET pid=? WHERE id=? AND state='queued'",(proc.pid,key))
        except (OSError,ValueError) as exc:
            self.set_state(key,'failed',str(exc))
            raise

    def publish(self,key,record):
        from .lab_tasks import JobCancelled
        directory=within_root(self.output,key)
        path=directory/'experiment.json'
        json_new(path,record)
        ref=file_reference(self.settings,path)
        with self.connection(True) as con:
            changed=con.execute("UPDATE lab_runs SET state='complete',progress='已发布',published=? WHERE id=? AND state='running'",
                                (encoded(ref),key)).rowcount
            if not changed:
                raise JobCancelled('发布前已取消，保留未发布文件')
            row=con.execute("SELECT spec,pins FROM lab_runs WHERE id=?",(key,)).fetchone()
            if record["id"]!=key or record["spec"]!=json.loads(row["spec"]) or record["sources"]!=json.loads(row["pins"]):
                raise ValueError("实验提交参数或来源不一致")
            from .experiments.catalog import accept
            # This is the durable publication decision, while cancellation is excluded by the transaction.
            accept(self.settings,"lab",key,ref)
        return ref


def active_process(pid):
    if not pid:
        return False
    if os.name=='nt':
        import ctypes
        from ctypes import wintypes
        k=ctypes.WinDLL('kernel32',use_last_error=True)
        k.OpenProcess.restype=wintypes.HANDLE
        handle=k.OpenProcess(0x1000,False,pid)
        if not handle:
            return False
        code=wintypes.DWORD()
        try:
            return bool(k.GetExitCodeProcess(wintypes.HANDLE(handle),ctypes.byref(code)) and code.value==259)
        finally:
            k.CloseHandle(wintypes.HANDLE(handle))
    try:
        os.kill(pid,0)
    except ProcessLookupError:
        return False
    return True


def interrupted(row):
    if row['state'] not in ('queued','running','cancelling'):
        return False
    if row['pid']:
        return not active_process(row['pid'])
    elapsed=datetime.now(timezone.utc)-datetime.fromisoformat(row['created'])
    return elapsed.total_seconds()>60
