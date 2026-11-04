"""冻结回放所需的有界、只读来源连接及保护记录。"""
import json

import duckdb
import pandas as pd

from .config import within_root
from .lake import sha256
from .open_returns import window_requirements
from .bulk_month import fingerprint


class FrozenReader:
    def __init__(self, settings):
        self.settings = settings
        self.inputs = {}
        self.read_rows = 0

    def file(self, ref, *, data_root=False):
        root = self.settings.data_root if data_root else self.settings.warehouse
        path = within_root(root, ref['path'])
        known = self.inputs.get(path)
        if known and known['sha256'] != ref['sha256']:
            raise ValueError(f'同路径冻结引用冲突 {path.name}')
        if not known:
            if sha256(path) != ref['sha256']:
                raise ValueError(f'冻结文件哈希不符 {path.name}')
            self.inputs[path] = dict(path=path.relative_to(root).as_posix(), sha256=ref['sha256'],
                                     root='data_root' if data_root else 'warehouse')
        return path

    def json(self, ref):
        return json.loads(self.file(ref).read_text(encoding='utf-8'))

    def calendar(self, ref):
        if ref.get('kind') == 'legacy':
            self.file(ref, data_root=True)
            self.file(dict(path=ref['manifest'], sha256=ref['manifest_sha256']), data_root=True)
        else:
            raw = ref['record']
            meta = self.json(dict(path=raw['manifest_path'], sha256=raw['manifest_sha256']))
            self.file(dict(path=meta['parquet_path'], sha256=meta['parquet_sha256']))

    def partition(self, base, table):
        manifest = self.json(base['manifest'])
        rows = [r for r in manifest['files'] if r['table'] == table]
        if len(rows) != 1 or manifest.get('research_ready') is not False:
            raise ValueError(f'冻结Core缺表、冲突或准入不符 {table}')
        part = rows[0]
        path = within_root(within_root(self.settings.warehouse, base['root']), part['path'])
        return self.file(dict(path=path.relative_to(self.settings.warehouse).as_posix(), sha256=part['sha256']))

    def confirm_unchanged(self):
        for path, ref in self.inputs.items():
            if sha256(path) != ref['sha256']:
                raise ValueError(f'运行期间输入发生变化 {path.name}')


def load_execution_bars(reader, history, partitions, calendar, identities, start, end, progress):
    """每月一次投影/按身份筛选；从完整冻结Mart连接新入选者，绝不沿用旧Top4行情缓存。"""
    bars, delisted, read_scope = {}, {}, []
    required = list(pd.period_range(start, end, freq='M').astype(str))
    refs = {r['path'].rsplit('/', 1)[-1].removesuffix('.json'): r for r in partitions}
    with duckdb.connect(config={'threads': 2, 'memory_limit': '768MB', 'temp_directory': '',
                                'autoload_known_extensions': False, 'autoinstall_known_extensions': False}) as con:
        for period in required:
            month = reader.json(refs[period])
            item = history['monthly'][period]
            if month['period'] != period or month['acceptance'] != history['_acceptance_ref']:
                raise ValueError('执行身份分区与冻结历史冲突')
            window = window_requirements(calendar, period, horizons=tuple(sorted(int(h) for h in month['labels'])))
            context = calendar[calendar.strftime('%Y-%m').isin(window['required_months'])]
            if fingerprint(context.strftime('%Y%m%d').tolist()) != month['calendar_hash']:
                raise ValueError('冻结Mart与回放日历窗口不一致')
            selected = reader.json(item['open_selection'])
            quality = reader.json(item['base_core']['quality'])
            opened = reader.json(selected['quality'])
            if (selected['base_core'] != item['base_core'] or opened['base_core'] != item['base_core']
                    or opened.get('financial_pass') is not True or not opened['coverage_complete']
                    or quality.get('structural_pass') is not True or quality.get('execution_complete') is not True):
                raise ValueError('冻结执行Core来源或质量门不符')
            mart = reader.file(month['partition'])
            for evidence in month.get('identity_evidence', []):
                reader.json(evidence)
            ids = con.execute('''SELECT stock_code,trade_date,security_id FROM read_parquet(?)
                WHERE security_id IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?''',
                [str(mart), sorted(identities), start, end]).df()
            if ids.duplicated(['security_id', 'trade_date']).any() or ids.security_id.isna().any():
                raise ValueError('执行身份缺失或重复')
            con.register('selected_keys', ids)
            merged = ids
            for table, columns in {
                'universe': ['identity_warning'],
                'daily_prices': ['open','high','low','close','limit_up','limit_down','trade_status_native','volume_shares','amount_cny'],
                'status_daily': ['is_st','is_suspended'],
                'adjusted_close': ['close_post'],
                'post_open': ['open_post','open_post_verified'],
            }.items():
                path = reader.partition(selected if table == 'post_open' else item['base_core'], table)
                projection = ','.join('p.'+c for c in ['stock_code','trade_date',*columns])
                frame = con.execute(f'''SELECT {projection} FROM read_parquet(?) p
                    JOIN selected_keys k USING(stock_code,trade_date)''', [str(path)]).df()
                merged = merged.merge(frame, on=['stock_code','trade_date'], how='left', validate='one_to_one', indicator=True)
                if not merged.pop('_merge').eq('both').all():
                    raise ValueError(f'{period} 新旧入选身份在冻结 {table} 缺少执行键')
            merged['trade_status_native'] = merged.trade_status_native.astype(str)
            for day, group in merged.groupby('trade_date'):
                bars[day] = {r.security_id:r for r in group.itertuples(index=False)}
            facts = []
            for key in ('pool_review','lifecycle_addendum'):
                if quality.get(key):
                    facts.extend((f['stock_code'],f['date']) for f in reader.json(quality[key]).get('facts_used', []) if f['kind']=='delisted')
            facts.extend((f['stock_code'],f['known_delisting_date']) for f in quality.get('known_later_delisted_coverage', []))
            code_map = dict(ids[['stock_code','security_id']].drop_duplicates().itertuples(index=False, name=None))
            for code, date in facts:
                identity = code_map.get(code,code)
                value = pd.Timestamp(date)
                if identity in delisted and value != delisted[identity]:
                    raise ValueError('冻结摘牌日期冲突')
                delisted[identity] = value
            reader.read_rows += len(merged)
            read_scope.append(dict(period=period, selected_security_days=len(merged), identities=ids.security_id.nunique()))
            progress(read_scope[-1])
    return bars, delisted, read_scope
