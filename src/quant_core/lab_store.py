"""Personal experiment index. Published model and account artifacts live under the configured data root."""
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

from .config import PROJECT_ROOT, within_root
from .lab_spec import title, variants
from .lake import json_new
from .market_month import file_reference
from .published_experiments import PublicationReader, research_sources


def encoded(obj):
    return json.dumps(obj,ensure_ascii=False,sort_keys=True,allow_nan=False,separators=(',',':'))


def digest(obj):
    return hashlib.sha256(encoded(obj).encode()).hexdigest()


def source_pins():
    return dict(price=research_sources(),finance={key:json.loads((PROJECT_ROOT/'config'/name).read_text(encoding='utf8'))
        for key,name in [('v9','ml_complete_release_v9.json'),('target_recovery_v1','target_recovery_release_v1.json')]})


def now():
    return datetime.now(timezone.utc).isoformat()


class LabStore:
    def __init__(self,settings):
        self.settings=settings
        self.workspace=PROJECT_ROOT/'.quant-workbench'
        self.db=self.workspace/'workspace.sqlite3'
        self.output=within_root(settings.warehouse,'models/research_lab_v1')

    @contextmanager
    def connection(self,write=False):
        if self.workspace.resolve()!=self.workspace or self.db.resolve()!=self.db or (self.db.exists() and self.db.stat().st_nlink!=1):
            raise ValueError('用户工作区路径异常')
        if write:
            self.workspace.mkdir(exist_ok=True)
        if not write and not self.db.exists():
            yield None
            return
        con=sqlite3.connect(self.db if write else self.db.as_uri()+'?mode=ro',uri=not write,timeout=15)
        con.row_factory=sqlite3.Row
        try:
            with con:
                if write:
                    con.execute('''CREATE TABLE IF NOT EXISTS lab_runs(
                        id TEXT PRIMARY KEY, token TEXT UNIQUE NOT NULL, name TEXT, model_name TEXT,
                        spec TEXT, pins TEXT, state TEXT, progress TEXT, published TEXT, parent TEXT, created TEXT, pid INTEGER)''')
                    con.execute('''CREATE TABLE IF NOT EXISTS lab_names(
                        model_id TEXT PRIMARY KEY,name TEXT NOT NULL)''')
                elif not con.execute("SELECT 1 FROM sqlite_master WHERE name='lab_runs'").fetchone():
                    yield None
                    return
                yield con
        finally:
            con.close()

    def list(self):
        with self.connection() as c:
            rows=[] if c is None else c.execute('SELECT * FROM lab_runs ORDER BY created DESC').fetchall()
        return [dict(r)|{'spec':json.loads(r['spec']),'published':json.loads(r['published']) if r['published'] else None} for r in rows]

    def get(self,key):
        if not re.fullmatch('[0-9a-f]{32}',key):
            raise ValueError('实验编号无效')
        with self.connection() as c:
            r=c.execute('SELECT * FROM lab_runs WHERE id=?',(key,)).fetchone() if c is not None else None
        if r is None:
            raise ValueError('未找到实验')
        return dict(r)|{k:json.loads(r[k]) if r[k] else None for k in ('spec','pins','published')}

    def register(self,spec,token,*,draft=False,parent=None):
        variants(spec)
        if not re.fullmatch('[0-9a-f]{32}',token):
            raise ValueError('请求编号无效')
        if parent:
            self.get(parent)
        key=uuid4().hex
        pins=source_pins()
        with self.connection(True) as c:
            c.execute('INSERT OR IGNORE INTO lab_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (key,token,title(spec['name']),title(spec['model_name']),encoded(spec),encoded(pins),
                 'draft' if draft else 'queued','已保存草稿' if draft else '等待执行',None,parent,now(),None))
            row=c.execute('SELECT id,spec FROM lab_runs WHERE token=?',(token,)).fetchone()
            if row['spec']!=encoded(spec):
                raise ValueError('提交编号对应不同的参数')
        return row['id'],row['id']==key

    def set_state(self,key,state,progress,ref=None,pid=None):
        with self.connection(True) as c:
            c.execute('UPDATE lab_runs SET state=?,progress=?,published=?,pid=? WHERE id=?',
                (state,str(progress)[:500],encoded(ref) if ref else None,pid,key))

    def rename(self,key,name,model=None):
        row=self.get(key)
        with self.connection(True) as c:
            c.execute('UPDATE lab_runs SET name=?,model_name=? WHERE id=?',
                      (title(name),title(model) if model is not None else row['model_name'],key))

    def model_name(self,model_id,default):
        with self.connection() as c:
            row=c.execute('SELECT name FROM lab_names WHERE model_id=?',(model_id,)).fetchone() if c is not None else None
        return row[0] if row else default

    def rename_model(self,model_id,name):
        with self.connection(True) as c:
            c.execute('INSERT OR REPLACE INTO lab_names VALUES(?,?)',(model_id,title(name)))

    def result(self,key):
        row=self.get(key)
        if row['state']!='complete' or not row['published']:
            raise ValueError('实验尚未完成发布')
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
            proc=subprocess.Popen([str(python),'-B',str(PROJECT_ROOT/'scripts/research_lab.py'),'worker',key],
                cwd=PROJECT_ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),start_new_session=os.name!='nt')
            with self.connection(True) as c:
                c.execute("UPDATE lab_runs SET pid=? WHERE id=? AND state='queued'",(proc.pid,key))
        except (OSError,ValueError) as exc:
            self.set_state(key,'failed',str(exc))
            raise

    def publish(self,key,record):
        directory=within_root(self.output,key)
        path=directory/'experiment.json'
        json_new(path,record)
        ref=file_reference(self.settings,path)
        self.set_state(key,'complete','已发布',ref)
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
    if row['state'] not in ('queued','running'):
        return False
    if row['pid']:
        return not active_process(row['pid'])
    elapsed=datetime.now(timezone.utc)-datetime.fromisoformat(row['created'])
    return elapsed.total_seconds()>60
