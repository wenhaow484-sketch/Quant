"""版本化的归母金额和归母 ROE。复用同一 CSMAR 公告、科目及更正查询。"""
from datetime import date
from pathlib import Path

import pandas as pd

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import cached_terms, checkpoint, pack
from .csmar_indicator_pit import Unavailable, decimal_value, dependencies, prior
from .csmar_sector_statements import SectorHistory
from .financial_factors import available_time
from .infra.artifacts import json_new, utc_now
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference

PROTOCOL = PROJECT_ROOT / 'config/style_characteristics_v1.json'
FROZEN = PROJECT_ROOT / 'config/csmar_four_age_release_v1.json'
SECTOR = PROJECT_ROOT / 'config/csmar_sector_release_v1.json'
REF = PROJECT_ROOT / 'docs/research_reference_summary.json'
NAMESPACE = 'style_characteristics_v1'
EXTRA = {'parent_profit': ('FS_Comins','B002000101','归属于母公司所有者的净利润'),
         'parent_equity': ('FS_Combas','A003100000','归属于母公司所有者权益合计'),
         'other_equity': ('FS_Combas','A003112000','其他权益工具')}
NATIVE = 'csmar.FI_T5.F053004C'
RECIPE = dict(formula='ttm_mean',terms=['parent_profit','parent_equity'])
FOUR = {'roa_ttm':'F050204C','revenue_yoy':'F081603B','leverage':'F011201A','cash_profit':'F060101B'}


def parent_amounts(values, period):
    """归母利润允许为负；平均归母权益的两个时点均须为正。"""
    flow = values[:1 if period.month == 12 else 3]
    ttm = None if None in flow else flow[0] if len(flow)==1 else flow[0]+flow[1]-flow[2]
    current, previous = values[-2:]
    if ttm is None or current is None or previous is None:
        return ttm, None, 'component_unavailable'
    if min(current,previous)<=0:
        return ttm, None, 'nonpositive_parent_equity_endpoint'
    return ttm, 2*ttm/(current+previous), None


def register_terms(book):
    lib = book.lib
    for table, field, name in EXTRA.values():
        info = lib.catalog['csmar.'+table+'.'+field]
        if (info['name'] != name or info['unit'] != '元' or info['printed_types'] != [['N',20,2]]
                or len(info['source_definitions']) != 1 or not lib.trusted[table]):
            raise ValueError('Unverified underlying DES or amount unit: '+field)
    native = lib.catalog[NATIVE]
    desc = next(iter(native['source_definitions'].values()))['definition']
    if '归属于母公司' not in desc or 'TTM' not in native['name'] or not lib.trusted['FI_T5']:
        raise ValueError('Unverified native parent ROE')
    lib.policy = dict(lib.policy,terms={k:v for k,v in lib.policy['terms'].items()
                      if k in ('assets','liabilities','revenue','profit','ocf')} | EXTRA)
    lib.specs = {k:{} for k in ('csmar.FI_T1.F011201A',NATIVE)}


def financial_shard(book, path, out):
    con = book.lib.con
    states = con.read_parquet(str(path)).order('security_id,starts').df()
    issuers = book.lib.issuers(states.security_id.unique().tolist(),'2018-03-31','2026-09-30')
    packed, ledger = [], []
    for security, section in states.groupby('security_id',sort=False):
        issuer = issuers.get(security)
        if issuer:
            cached_terms(issuer,ledger)
        for old in section.itertuples(index=False):
            day = pd.Timestamp(old.starts).date()
            row = dict(security_id=security,state_day=day)
            packed.append(row)
            p = date.fromisoformat(old.period) if isinstance(old.period,str) else None
            if not p or not issuer or (day-p).days>250 or not issuer.seen.date()<=day<=issuer.last.date():
                row['roe_reason'] = 'stale_report' if p and (day-p).days>250 else 'missing_eligible_report_or_identity'
                continue
            public, problem, _ = issuer.public[p]
            if problem or public>=day:
                row['roe_reason'] = problem or 'not_yet_disclosed'
                continue
            stamp = pd.Timestamp(day,tz='Asia/Shanghai')+pd.Timedelta(hours=15,minutes=1)
            missing, versions, days = [], [], []
            def amount(name, period):
                try:
                    fact = book.revision_term(issuer,name,period,stamp)
                except Unavailable as exc:
                    missing.append(name+'@'+str(period)+'/'+str(exc))
                    return None
                versions.append(fact['version_path'])
                days.append(str(fact['public_day']))
                return fact['value']
            parts = [amount(n,period) for n,period in dependencies(RECIPE,p)]
            ttm, roe, reason = parent_amounts(parts,p)
            row.update(parent_profit=parts[0],parent_profit_ttm=ttm,parent_equity=parts[-2],
                       previous_parent_equity=parts[-1],parent_public_day=max(days,default=None))
            revised = any(x!='supplier_supported_no_reported_change' for x in versions)
            natives = [v for v in issuer.data['FI_T5'][p] if v['Source']=='0' and v['Typrep']=='A']
            native = decimal_value(natives[0]['F053004C']) if len(natives)==1 else None
            if roe is not None and native is not None and abs(roe-native)>decimal_value('0.00000051') and not revised:
                reason, roe = 'unresolved_native_formula_difference', None
            row.update(parent_roe_ttm=roe,roe_native=native,roe_reason=reason or 'dated_parent_components',
                       parent_detail='|'.join(missing) or None)
            row['other_equity'] = amount('other_equity',p)
            row['assets'] = amount('assets',p)
            row['liabilities'] = amount('liabilities',p)
            row['prior_revenue'] = amount('revenue',prior(p))
            row['revenue_ytd'] = amount('revenue',p)
            row['consolidated_profit_ytd'] = amount('profit',p)
            row['ocf_ytd'] = amount('ocf',p)
    frame = pd.DataFrame(packed)
    for col in ('parent_profit','parent_profit_ttm','parent_equity','previous_parent_equity','roe_native',
                'parent_roe_ttm','other_equity','assets','liabilities','prior_revenue','revenue_ytd',
                'consolidated_profit_ytd','ocf_ytd'):
        frame[col] = pd.to_numeric(frame.get(col),errors='coerce').astype('float64') if col in frame else float('nan')
    for col in ('parent_detail','parent_public_day'):
        if col not in frame:
            frame[col] = None
    if frame.duplicated(['security_id','state_day']).any() or len(frame)!=len(states):
        raise ValueError('finance state keys changed')
    files = {k:out/(k+'.parquet') for k in ('states','terms')}
    parquet_new(frame,files['states'])
    parquet_new(pd.DataFrame(ledger,columns=['security_id','period','term','first_used','reason','detail']),files['terms'])
    return files,dict(states=len(frame),finite_roe=int(frame.parent_roe_ttm.count()),facts=len(ledger))


def build_finance(settings):
    from .replay_inputs import FrozenReader
    reader = FrozenReader(settings)
    old, supplement = read(FROZEN)['panel'], read(SECTOR)['supplement']
    deps = dict(protocol=sha256(PROTOCOL),panel=old,sector=supplement,implementation=sha256(Path(__file__)))
    root = settings.mart/NAMESPACE/'finance'/fingerprint(deps)
    with exclusive_file_lock(settings.state/'style-finance-v1.lock'), SectorHistory(settings) as book:
        register_terms(book)
        refs = []
        for i, source in enumerate(reader.json(old)['shards']):
            shard = reader.json(source)
            path = reader.file(shard['outputs']['states'])
            folder = root/f'{i:03}'
            checkpoint(settings,reader,folder,dict(**deps,shard=source),lambda out: financial_shard(book,path,out))
            refs.append(file_reference(settings,folder/'manifest.json'))
            if i%10==0:
                print('finance',i+1,flush=True)
        target = root/'manifest.json'
        if not target.exists():
            json_new(target,dict(kind='style_parent_amounts',dependencies=deps,shards=refs,created_at=utc_now()))
        if read(target)['shards']!=refs:
            raise ValueError('published shard references differ')
        return file_reference(settings,target)
