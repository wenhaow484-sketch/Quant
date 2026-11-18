"""Local organization for research runs. Published manifests remain immutable."""
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3
from uuid import uuid4

from .lab_spec import title


def exists(con, table):
    return con is not None and con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def roots(rows):
    by_id = {r['id']: r for r in rows}
    result = {}
    for key in by_id:
        path = []
        node = key
        while node not in result and by_id[node]['parent']:
            if node in path or by_id[node]['parent'] not in by_id:
                raise ValueError('运行的复制来源缺失或循环，无法迁移')
            path.append(node)
            node = by_id[node]['parent']
        root = result.get(node, node)
        result[key] = root
        result.update(dict.fromkeys(path, root))
    return result


def backup_workspace(db):
    folder = db.parent / 'backups'
    folder.mkdir(exist_ok=True)
    if folder.resolve() != folder:
        raise ValueError('工作区备份路径异常')
    filename = folder / ('before-studies-' + uuid4().hex + '.sqlite3')
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as source, \
            closing(sqlite3.connect(filename)) as copy:
        source.backup(copy)
        if copy.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('工作区备份未通过完整性核验')
        # 比对整个 SQLite 快照，包括旧的备注、别名和失败记录。
        if list(source.iterdump()) != list(copy.iterdump()):
            raise ValueError('迁移前备份与原工作区不一致')
    return filename


def ensure_studies(con, db):
    if exists(con, 'lab_studies'):
        return
    con.execute('BEGIN IMMEDIATE')
    if exists(con, 'lab_studies'):
        return
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone():
        backup_workspace(db)
    con.execute('''CREATE TABLE IF NOT EXISTS lab_runs(
        id TEXT PRIMARY KEY, token TEXT UNIQUE NOT NULL, name TEXT, model_name TEXT,
        spec TEXT, pins TEXT, state TEXT, progress TEXT, published TEXT, parent TEXT, created TEXT, pid INTEGER)''')
    con.execute('''CREATE TABLE IF NOT EXISTS lab_names(
        model_id TEXT PRIMARY KEY,name TEXT NOT NULL)''')
    con.execute("""CREATE TABLE lab_studies(
        id TEXT PRIMARY KEY, name TEXT NOT NULL, created TEXT NOT NULL,
        category TEXT NOT NULL CHECK(category IN ('mine','example')))""")
    con.execute("""CREATE TABLE lab_memberships(
        run_id TEXT PRIMARY KEY REFERENCES lab_runs(id), study_id TEXT NOT NULL REFERENCES lab_studies(id))""")
    con.execute('CREATE INDEX lab_members_by_study ON lab_memberships(study_id)')
    con.execute("""CREATE TABLE lab_views(
        scope TEXT NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(scope,field))""")
    rows = con.execute('SELECT id,parent,name,created FROM lab_runs').fetchall()
    families = roots(rows)
    con.executemany("INSERT INTO lab_studies VALUES(?,?,?,'mine')",
                    [(r['id'], r['name'], r['created']) for r in rows if families[r['id']] == r['id']])
    con.executemany('INSERT INTO lab_memberships VALUES(?,?)', families.items())


class Studies:
    """Methods share the store's checked SQLite connection and transaction."""
    def studies(self):
        with self.connection() as con:
            if not exists(con, 'lab_studies'):
                rows = self.list()
                families = roots(rows)
                result = [dict(id=r['id'], name=r['name'], created=r['created'], category='mine',
                               activity=max(x['created'] for x in rows if families[x['id']]==r['id']))
                          for r in rows if families[r['id']]==r['id']]
                return sorted(result, key=lambda s:s['activity'], reverse=True)
            return [dict(r) for r in con.execute("""SELECT s.*,max(s.created,coalesce(max(r.created),s.created)) activity
                FROM lab_studies s LEFT JOIN lab_memberships m ON m.study_id=s.id
                LEFT JOIN lab_runs r ON r.id=m.run_id GROUP BY s.id ORDER BY activity DESC,s.id""")]

    def new_study(self, name, category='mine'):
        if category not in ('mine', 'example'):
            raise ValueError('未知实验分类')
        key = uuid4().hex
        with self.connection(True) as con:
            con.execute('INSERT INTO lab_studies VALUES(?,?,?,?)',
                        (key, title(name), datetime.now(timezone.utc).isoformat(), category))
        return key

    def rename_study(self, study, name):
        with self.connection(True) as con:
            if con.execute('UPDATE lab_studies SET name=? WHERE id=?',(title(name),study)).rowcount!=1:
                raise ValueError('实验不存在')

    def move_run(self, run, study):
        with self.connection(True) as con:
            if not con.execute('SELECT 1 FROM lab_studies WHERE id=?',(study,)).fetchone():
                raise ValueError('目标实验不存在')
            if con.execute('UPDATE lab_memberships SET study_id=? WHERE run_id=?',(study,run)).rowcount!=1:
                raise ValueError('运行不存在')

    def migrate(self, example_runs=()):
        with self.connection(True) as con:
            for run in example_runs:
                if con.execute("""UPDATE lab_studies SET category='example' WHERE id=(
                    SELECT study_id FROM lab_memberships WHERE run_id=?)""",(run,)).rowcount!=1:
                    raise ValueError('未找到指定的示例运行')

    def view(self, scope):
        with self.connection() as con:
            if not exists(con, 'lab_views'):
                return {}
            return {r['field']:json.loads(r['value']) for r in
                    con.execute('SELECT field,value FROM lab_views WHERE scope=?',(scope,))}

    def save_view(self, scope, values):
        changes = [(scope, str(k), json.dumps(v, ensure_ascii=False, allow_nan=False)) for k,v in values.items()]
        if any(len(raw)>200000 for _,_,raw in changes):
            raise ValueError('暂存的界面设置过大')
        if changes:
            with self.connection(True) as con:
                con.executemany("""INSERT INTO lab_views VALUES(?,?,?) ON CONFLICT(scope,field)
                    DO UPDATE SET value=excluded.value WHERE value!=excluded.value""", changes)
