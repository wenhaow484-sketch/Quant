"""Personal groups, historical links and page state on an isolated SQLite workspace."""
from pathlib import Path
from contextlib import closing
import json
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from quant_core.lab_spec import defaults
from quant_core.lab_store import LabStore, encoded
from quant_core.lab_prediction_range import validate_interval
from quant_core.lab_studies import roots
from quant_core.lake import sha256


class StudyTests(unittest.TestCase):
    def test_commission_comparison_requires_same_signals_and_execution_context(self):
        from ui.rank_exit_history import commission_basis, commission_label
        spec = {'factor':'mine_traded_money','pool':'main_chinext','costs':defaults()['fees'],
                'code':{'rank_exit.py':'engine','lab_spec.py':'defaults'}}
        book = {'start':'2013-01-04','end':'2026-11-27','spec':spec,
                'outputs':{'selections':{'sha256':'ranks'},'price_checks':{'sha256':'bars'}}}
        old = spec | {'costs':spec['costs'] | {'commission':.0003}}
        self.assertEqual((commission_label(spec), commission_label(old)), ('佣金万一','佣金万三'))
        self.assertEqual(commission_basis(book), commission_basis(book | {'spec':old}))
        for changed in (old | {'pool':'shsz'}, old | {'costs':old['costs'] | {'minimum':0}},
                        old | {'code':{'rank_exit.py':'other','lab_spec.py':'defaults'}}):
            self.assertNotEqual(commission_basis(book), commission_basis(book | {'spec':changed}))
        self.assertNotEqual(commission_basis(book), commission_basis(book | {
            'outputs':book['outputs'] | {'selections':{'sha256':'other ranks'}}}))

    def test_hidden_account_fees_reuse_saved_editor_terms(self):
        from datetime import date
        from ui.research_lab import fees_from_editor

        config = defaults()
        raw = config['fees']
        self.assertEqual(fees_from_editor(config, {})['fees'], raw)
        segment = dict(date='2025-01-06', **(raw | {'commission': .0003}))
        config['segments'] = [segment]
        fields = dict(le_commission=2., le_stamp_policy='custom', le_fee_count=2,
                      le_seg0_minimum=4., le_segment_1=date(2025,1,7), le_seg1_slippage=5.)
        terms = fees_from_editor(config, fields)
        self.assertEqual(terms, dict(fees=raw | {'commission': .0002}, stamp_policy='custom',
            segments=[segment | {'minimum': 4.},
                      raw | {'date':'2025-01-07','commission': .0002,'slippage': .0005}]))
        self.assertEqual(config['fees']['commission'], .0001)
        self.assertEqual(fees_from_editor(config, {'le_fee_count':0})['segments'], [])

    def setUp(self):
        folder=TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root=Path(folder.name)
        patches=(patch('quant_core.lab_store.PROJECT_ROOT',root),patch('quant_core.lab_store.source_pins',return_value={}))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.store=LabStore(SimpleNamespace(warehouse=root/'lake'))

    def test_one_study_can_hold_many_runs_and_cross_study_copies(self):
        store=self.store
        first=store.new_study('相同名称')
        other=store.new_study('相同名称')
        token=uuid4().hex
        original=defaults()
        a,created=store.register(original,token,study=first,draft=True)
        self.assertTrue(created)
        self.assertEqual(store.register(original,token,study=first,draft=True),(a,False))
        with self.assertRaises(ValueError):
            store.register(original,token,study=other)
        b,_=store.register(original|{'positions':8},uuid4().hex,study=first)
        c,_=store.register(original|{'positions':12},uuid4().hex,study=other,parent=b)
        store.rename_study(first,'短周期')
        store.move_run(b,other)
        self.assertEqual({r['id'] for r in store.list(first)},{a})
        self.assertEqual({r['id'] for r in store.list(other)},{b,c})
        self.assertEqual(store.get(c)['parent'],b)
        self.assertEqual(store.get(a)['spec'],original)
        self.assertEqual(len(store.studies()),2)

    def test_old_records_backup_idempotence_and_read_only_fallback(self):
        store=self.store
        store.workspace.mkdir()
        a,b,c=(uuid4().hex for _ in range(3))
        with closing(sqlite3.connect(store.db)) as con, con:
            con.execute('CREATE TABLE lab_runs(id TEXT PRIMARY KEY,token TEXT UNIQUE,name TEXT,model_name TEXT,spec TEXT,pins TEXT,state TEXT,progress TEXT,published TEXT,parent TEXT,created TEXT,pid INTEGER)')
            for key,parent,state in ((a,None,'complete'),(b,a,'failed'),(c,None,'draft')):
                con.execute('INSERT INTO lab_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(key,uuid4().hex,'同名','模型',encoded(defaults()),'{}',state,'历史',None,parent,'2026-01-01T00:00:00+00:00',None))
            con.execute('CREATE TABLE notes(content TEXT)')
            con.execute("INSERT INTO notes VALUES('备注')")
        original=store.get(b)
        self.assertEqual({r['id'] for r in store.list(a)},{a,b})
        self.assertEqual({s['id'] for s in store.studies()},{a,c})
        self.assertFalse((store.workspace/'backups').exists())
        store.migrate([b])
        store.migrate([b])
        backups=list((store.workspace/'backups').glob('*.sqlite3'))
        self.assertEqual(len(backups),1)
        with closing(sqlite3.connect(backups[0])) as backup:
            self.assertEqual(backup.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(backup.execute('SELECT content FROM notes').fetchone()[0],'备注')
            self.assertEqual(backup.execute('SELECT count(*) FROM lab_runs').fetchone()[0],3)
        self.assertEqual(store.get(b),original)
        self.assertEqual({s['id']:s['category'] for s in store.studies()},{a:'example',c:'mine'})

    def test_view_updates_are_independent_and_never_submit(self):
        self.assertEqual(self.store.view('account/a'),{})
        self.assertFalse(self.store.db.exists())
        self.store.save_view('account/a',dict(phase=2,benchmark='中证500'))
        self.store.save_view('account/a',dict(date='2025-01-07'))
        self.store.save_view('account/b',dict(phase=0))
        self.assertEqual(self.store.view('account/a'),dict(phase=2,date='2025-01-07',benchmark='中证500'))
        self.assertEqual(self.store.view('account/b'),{'phase':0})
        self.assertEqual(self.store.list(),[])
        self.assertEqual(self.store.studies(),[])

    def test_names_of_existing_sweep_accounts_survive_reopen_move_and_duplicate_names(self):
        from ui.study_catalog import Catalog
        store = self.store
        self.assertEqual(store.account_names(), {})
        self.assertFalse(store.db.exists())
        a, b = store.new_study('原实验'), store.new_study('另一实验')
        model = {'id':'trained-version', 'name':'原版本', 'algorithm':'Ridge', 'horizon':5}
        def published(study, mode, positions):
            spec = defaults() | {'mode':mode}
            run, _ = store.register(spec, uuid4().hex, study=study)
            items = [dict(spec=spec | {'positions':n}, prediction=model, account={'model':model['id']})
                     for n in positions]
            (store.output/run).mkdir(parents=True)
            store.set_state(run, 'running', '合成发布测试')
            ref = store.publish(run, dict(id=run, sources={}, spec=spec, created=store.get(run)['created'], results=items))
            return run, ref
        run, ref = published(a, 'train', [4,8,12])
        peer, peer_ref = published(b, 'replay', [8])
        links = [f'local/{run}/{i}' for i in range(3)]
        defaults_before = Catalog(store).account_labels(a, model['id'])
        with store.connection() as con:
            self.assertIsNone(con.execute("SELECT 1 FROM sqlite_master WHERE name='lab_account_names'").fetchone())
        for index, name in ((-1,'越界'), (3,'越界'), (True,'越界'), (0,'  '), (0,'x'*101)):
            with self.assertRaises(ValueError):
                store.rename_account(run, index, name)
        with self.assertRaises(ValueError):
            store.rename_account('frozen/price_volume_v1/M0', 0, '冻结')
        with self.assertRaises(ValueError):
            store.rename_model('hash:M0', '冻结')
        store.rename_account(run, 0, '初名')
        store.rename_account(run, 0, '  对照  ')
        store.rename_account(run, 2, '对照')
        store.rename(run, '持仓对照')
        store.rename_study(a, '新实验')
        store.rename_model(model['id'], '新版本')
        reopened = LabStore(store.settings)
        c = Catalog(reopened)
        self.assertEqual(c.runs[run]['name'], '持仓对照')
        self.assertEqual(c.studies[a]['name'], '新实验')
        self.assertEqual(reopened.account_names(), {links[0]:'对照',links[2]:'对照'})
        named = c.account_labels(a, model['id'])
        self.assertEqual(named[links[1]], defaults_before[links[1]])
        self.assertTrue(named[links[0]].startswith('对照 · 持仓 4 只'))
        self.assertTrue(named[links[2]].startswith('对照 · 持仓 12 只'))
        self.assertEqual(c.model_entries(a), c.model_entries(b))
        self.assertIn('新版本', c.model_entries(b)[model['id']])
        self.assertEqual(len(reopened.list()), 2)
        reopened.move_run(run, b)
        self.assertEqual(Catalog(reopened).target(links[2])['study'], b)
        self.assertEqual(reopened.account_names()[links[2]], '对照')
        for key, original in ((run, ref),(peer, peer_ref)):
            self.assertEqual(sha256(store.settings.warehouse/original['path']), original['sha256'])
            self.assertEqual(reopened.result(key)['results'][0]['prediction']['name'], '原版本')

    def test_broken_lineage_and_dates(self):
        for rows in ([dict(id='a',parent='b')],[dict(id='a',parent='b'),dict(id='b',parent='a')]):
            with self.assertRaises(ValueError):
                roots(rows)
        calendar=['2025-01-02','2025-01-03','2025-01-06']
        validate_interval(calendar,calendar[1:],'2025-01-03','2025-01-05')
        with self.assertRaises(ValueError):
            validate_interval(calendar,calendar[1:],'2025-01-02','2025-01-06')

    def test_replayed_model_keeps_training_date_and_distinct_account_links(self):
        from ui.study_catalog import Catalog,dated_labels,local_date
        base=defaults()
        def result(positions):
            return dict(prediction=dict(id='model',name='短周期',algorithm='Ridge',horizon=5),
                        spec=base|dict(positions=positions),account={})
        trained=dict(created='2026-01-01T17:00:00+00:00',results=[result(4),result(8)])
        replay=dict(created='2026-03-01T00:00:00+00:00',results=[result(8)])
        store=SimpleNamespace(
            studies=lambda:[dict(id='a'),dict(id='b')],
            list=lambda:[dict(id='r',spec=dict(mode='replay'),study_id='b',state='complete'),
                         dict(id='t',spec=dict(mode='train'),study_id='a',state='complete')],
            result={'r':replay,'t':trained}.get,model_name=lambda _,name:name,account_names=dict)
        catalog=Catalog(store)
        self.assertEqual(catalog.counts('a'),(1,2))
        self.assertEqual(catalog.counts('b'),(1,1))
        self.assertEqual(catalog.models['model']['owner'],'a')
        self.assertEqual(catalog.models['model']['source'],'local/t/0')
        self.assertEqual(catalog.model_entries('a'),catalog.model_entries('b'))
        self.assertIn('2026-01-02',catalog.model_entries('b')['model'])
        self.assertIn('2026-03-01',catalog.account_labels('b','model')['local/r/0'])
        self.assertEqual(catalog.target('local/r/0')['study'],'b')
        self.assertNotEqual(catalog.account_labels('a','model')['local/t/0'],catalog.account_labels('a','model')['local/t/1'])
        for invalid in ('local/r/2','frozen/price_volume_v1/M0_static'):
            with self.assertRaises(ValueError):
                catalog.target(invalid)
        choices=dated_labels((i,'同名',trained['created']) for i in ('u','v'))
        self.assertEqual(len(set(choices.values())),2)
        self.assertIn(local_date(trained['created'],True),choices['u'])

    def test_single_factor_related_accounts_respect_role_source_and_date(self):
        from ui import rank_exit_history
        from ui.study_catalog import Catalog
        folder = self.store.settings.warehouse
        folder.mkdir(parents=True,exist_ok=True)
        anchor = 'local/run/0'
        admission = {'path':'mining.json','sha256':'f'*64}
        rule = '跌出前4名卖出'
        spec = dict(factor='mine_traded_money',admission=admission,keep=4,size=4,initial=1e6,
                    costs=dict(commission=.0003, minimum=5., stamp=.0005, slippage=.001))
        self.assertEqual(rank_exit_history.rule_key(spec), rule)
        self.assertNotEqual(rank_exit_history.rule_key(spec | {'costs': defaults()['fees']}), rule)
        report = folder/'daily.json'
        report.write_text(json.dumps(dict(kind=rank_exit_history.STUDY,spec=spec,summary={},
                                         start='2013-01-04',end='2026-10-30')),encoding='utf-8')
        ref = dict(path=report.name,sha256=sha256(report))
        idx = folder/'index.json'
        idx.write_text(json.dumps(dict(published_date='2026-11-25',admission=admission,accounts={rule:ref},
                                       related_fixed_account={'study':'study','account':anchor})),encoding='utf-8')
        pred = dict(id='model',name='20 日 · 最佳单因子',algorithm='SingleFactor',horizon=20,
                    score_factors=['mine_traded_money'])
        created = '2026-11-22T10:00:00+08:00'
        record = dict(created=created,sources={'factor_mining':{'release':admission}},
                      results=[dict(prediction=pred,spec=defaults(),account={})])
        store = SimpleNamespace(settings=self.store.settings,studies=lambda:[dict(id='study',created=created)],
            list=lambda:[dict(id='run',name='run',spec=dict(mode='train'),study_id='study',state='complete')],
            result=lambda _:record,model_name=lambda _,name:name,account_names=dict)
        with patch.object(rank_exit_history,'INDEX',idx):
            catalog = Catalog(store)
            self.assertEqual(catalog.models['model']['name'],'最佳单因子')
            self.assertEqual(catalog.counts('study'),(1,2))
            self.assertEqual(catalog.event_dates('study'),{'2026-11-22','2026-11-25'})
            key = 'rank-exit/'+ref['sha256']
            self.assertEqual(catalog.target(key)['anchor'],anchor)
            self.assertIn(key,catalog.account_labels('study','model'))
            record['sources']['factor_mining']['release'] = dict(admission,sha256='0'*64)
            other = Catalog(store)
            self.assertEqual(other.counts('study'),(1,1))
            self.assertTrue(other.issues['study'])
