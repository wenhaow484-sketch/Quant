"""Typed read-only bridge for schema 1/2 publications; never coerces legacy Research."""
from functools import lru_cache
import json
import logging
from pathlib import Path
from time import perf_counter

import duckdb
import pandas as pd

from .config import PROJECT_ROOT, within_root
from .experiment_inputs import read_experiment
from .experiment_plan import ExperimentPlan, checked_reference, exact_keys
from .lake import sha256
from .replay_inputs import FrozenReader


@lru_cache(maxsize=16384)
def _file_digest(path, signature):
    return sha256(path)


class PublicationReader(FrozenReader):
    """Recheck signatures on every read; cache is content-version aware, not path-only."""
    def file(self, ref, *, data_root=False):
        checked_reference({k: ref[k] for k in ('path', 'sha256')})
        root = self.settings.data_root if data_root else self.settings.warehouse
        path = within_root(root, ref['path'])
        previous = self.inputs.get(path)
        if previous and previous['sha256'] != ref['sha256']:
            raise ValueError('同路径冻结引用冲突')
        def signature():
            stat = path.stat()
            return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino
        before = signature()
        if _file_digest(path, before) != ref['sha256'] or before != signature():
            raise ValueError('冻结文件哈希不符：'+path.name)
        self.inputs[path] = dict(path=ref['path'], sha256=ref['sha256'], root='data_root' if data_root else 'warehouse')
        return path


def research_sources():
    value = json.loads((PROJECT_ROOT/'config/research_sources_v1.json').read_text(encoding='utf-8'))
    for item in value.values():
        exact_keys(item, ('title', 'comparison'), '研究来源')
        checked_reference(item['comparison'])
    return value


class PublishedStudy:
    def __init__(self, settings, reference):
        checked_reference(reference)
        self.settings, self.reference = settings, reference
        self.reader = PublicationReader(settings)
        self.report = read_experiment(settings, reference, reader=self.reader)
        self.schema = self.report['schema_version']
        expected = 'price_volume_comparison_v1' if self.schema == 1 else 'scheduled_comparison_v1'
        if self.report['kind'] != expected:
            raise ValueError('研究入口需要明确类型的完整比较发布清单')
        self.plan = ExperimentPlan.from_record(self.report['configuration'])
        refs = self.report['experiments'] if self.schema == 1 else [self.report['experiment']]
        self.runs = []
        for ref in refs:
            run = read_experiment(settings, ref, reader=self.reader)
            expected_run = 'price_volume_experiment_v1' if self.schema == 1 else 'scheduled_experiment_v1'
            if (run['kind'] != expected_run or run['plan_hash'] != self.plan.plan_hash
                    or run['registration'] != self.report['registration']
                    or run['backtest_contract'] != self.plan.backtest.record()):
                raise ValueError('实验、方案、注册或回测契约来源冲突')
            self.runs.append((ref, run))
        if self.schema == 1 and [run['model_name'] for _, run in self.runs] != [m.name for m in self.plan.models]:
            raise ValueError('比较没有包含完整预注册特征组合')
        self.cells = {}
        for ref, run in self.runs:
            names = [run['model_name']] if self.schema == 1 else run['cells']
            if self.schema == 2:
                expected_cells = {m.name+'_'+p for m in self.plan.models for p in self.plan.training_schedule['policies']}
                if set(names) != expected_cells or len(names) != len(expected_cells):
                    raise ValueError('季度实验缺少预注册单元或存在额外单元')
            for name in names:
                model = next((m for m in self.plan.models if name == m.name or name.startswith(m.name+'_')), None)
                if model is None or name in self.cells:
                    raise ValueError('未知或重复实验单元')
                actual = [run['feature_names']] if self.schema == 1 else [v['feature_names'] for v in run['model_versions'] if v['feature_model']==model.name]
                if not actual or any(features != list(model.feature_names) for features in actual):
                    raise ValueError('实际模型特征与注册配置不一致')
                self.cells[name] = dict(algorithm='XGBoost', feature_names=list(model.feature_names),
                    schedule='fixed_static' if self.schema == 1 else name.removeprefix(model.name+'_'),
                    reference=ref, run=run, prefix='' if self.schema == 1 else name+'/')
        self.registration = self.reader.json(self.report['registration'])
        if self.registration['plan_hash'] != self.plan.plan_hash:
            raise ValueError('预注册来源不匹配')

    @property
    def provenance(self):
        return dict(comparison=self.reference['sha256'], plan=self.plan.plan_hash,
                    data=self.plan.inputs['acceptance']['sha256'])

    def table(self, name, *, cell=None, phase=None, page=0, limit=200, start=None, end=None):
        """Only recorded output names and typed filters; bounded result size."""
        if type(page) is not int or page < 0 or type(limit) is not int or not 1 <= limit <= 6000:
            raise ValueError('查询分页超出范围')
        run = self.report if cell is None else self.cells[cell]['run']
        key = name+'.parquet' if cell is None else self.cells[cell]['prefix']+name+'.parquet'
        if key not in run['outputs']:
            raise ValueError('该版本没有所选结果：'+name)
        path = self.reader.file(run['outputs'][key])
        begin = perf_counter()
        with duckdb.connect(config={'threads':2, 'memory_limit':'384MB', 'temp_directory':'',
                'autoload_known_extensions':False, 'autoinstall_known_extensions':False}) as con:
            columns = con.execute('DESCRIBE SELECT * FROM read_parquet(?)', [str(path)]).df().column_name.tolist()
            conditions, params = [], [str(path)]
            if phase is not None:
                if type(phase) is not int or phase not in self.plan.phases or 'phase' not in columns:
                    raise ValueError('相位参数不兼容')
                conditions.append('phase=?'); params.append(phase)
            date_key = next((k for k in ('date', 'trade_date', 'entry_date') if k in columns), None)
            if start is not None and end is not None:
                if date_key is None or start > end:
                    raise ValueError('日期参数不兼容')
                conditions.append(f'{date_key} BETWEEN ? AND ?'); params.extend([start, end])
            where = ' WHERE '+' AND '.join(conditions) if conditions else ''
            order = [k for k in ('date', 'trade_date', 'model', 'phase', 'security_id', 'stock_code', 'entry_date') if k in columns]
            sql = 'SELECT * FROM read_parquet(?)'+where
            if order:
                sql += ' ORDER BY '+','.join(order)
            frame = con.execute(sql+' LIMIT ? OFFSET ?', params+[limit, page*limit]).df()
        logging.getLogger('quant.workbench').info('published_%s ms=%.1f rows=%d', name, (perf_counter()-begin)*1000, len(frame))
        return frame

    def diagnostic_inputs(self):
        """Use the original feature audit, not current code's feature cache lookup."""
        candidates = [(ref, run) for ref, run in self.runs if run.get('feature_audit')]
        if not candidates:
            raise ValueError('所选实验缺少冻结特征审计')
        ref, run = candidates[-1]
        audit = self.reader.json(run['feature_audit'])
        if audit.get('status') != 'complete' or audit['plan_hash'] != self.plan.plan_hash:
            raise ValueError('特征审计来源不符')
        baseline = self.reader.json(self.plan.inputs['baseline'])
        if baseline['acceptance'] != self.plan.inputs['acceptance']:
            raise ValueError('Mart来源冲突')
        marts = {Path(r['path']).stem:r for r in baseline['partitions']}
        features = {}
        for part_ref in audit['features']:
            part = self.reader.json(part_ref)
            period = part['dependencies']['period']
            if (period in features or part.get('status') != 'complete' or part.get('research_ready') is not False
                    or part['dependencies']['definitions'] != self.plan.features['definitions']):
                raise ValueError('特征定义、分区或状态冲突')
            self.reader.file(part['partition'])
            features[period] = (part_ref, part)
        if set(marts) != set(features):
            raise ValueError('冻结Mart与特征分区月份不一致')
        return marts, features, dict(experiment=ref, feature_audit=run['feature_audit'])

    def factor_sources(self, factor_id):
        """References, not copied values or a claim of single-factor effectiveness."""
        cells = {name:info['reference'] for name,info in self.cells.items() if factor_id in info['feature_names']}
        run = self.runs[-1][1]
        return dict(comparison=self.reference, value_source=self.plan.inputs['baseline'] if factor_id.startswith('mom_')
                    else run['feature_audit'], model_and_portfolio_cells=cells,
                    admission='historical_research_only', single_factor='requires_independent_diagnostic')

    def prediction_deltas(self):
        values = self.reader.json(self.report['outputs']['paired_uncertainty.json'])
        rows = []
        for comparison, metrics in values.items():
            for metric, result in metrics.items():
                if metric not in ('ic','rank_ic','top4_return'):
                    continue
                rows.append(dict(comparison=comparison, metric=metric, mean_delta=result['mean'],
                    days=result['days'], block21_low=result['block_21_ci95'][0],
                    block21_high=result['block_21_ci95'][1], block42_low=result['block_42_ci95'][0],
                    block42_high=result['block_42_ci95'][1]))
        return pd.DataFrame(rows)
