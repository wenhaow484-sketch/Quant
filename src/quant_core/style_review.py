"""只读浏览 7+1 发布，不执行采集、模型估计或组合重放。"""
from datetime import date
import re

import duckdb
import pandas as pd

from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_library import local_stamp
from .csmar_indicator_pit import Unavailable, dependencies
from .csmar_sector_statements import SectorHistory
from .infra.publication import PublicationReader
from .infra.hashing import sha256
from .style_finance import FOUR, PROTOCOL, RECIPE, register_terms
from .style_market import common_value
from .style_panel import FEATURES, PINS

COVERAGE_FIELDS = list(FEATURES)+['value_both','seven_complete','financial_four']


def catalogue():
    definitions=read(PROTOCOL)['features']
    source=dict(size='事件日可核验',bp='事件日可核验',ep='普通股TTM分配证据不足',parent_roe_ttm='新增归母金额派生')
    return pd.DataFrame([dict(id=f,name=v[0],formula=v[1],unit=v[2],source=v[3],group=v[4],direction=v[5],
                              path=source.get(f,'复用原250日发布')) for f,v in definitions.items()])


class StyleReview:
    def __init__(self,settings):
        self.settings=settings
        self.pins=read(PINS)
        self.r=PublicationReader(settings)
        self.panel=self.r.json(self.pins['panel'])
        if (self.panel['dependencies']['protocol']!=sha256(PROTOCOL) or
                any(self.panel['dependencies'][k]!=self.pins[k] for k in ('finance','market')) or
                self.panel['dependencies']['protocol']!=self.r.json(self.pins['finance'])['dependencies']['protocol']
                or self.panel['dependencies']['protocol']!=self.r.json(self.pins['market'])['dependencies']['protocol']
                or self.panel['statistics']['rows']!=read(PROTOCOL)['expected_rows'] or len(self.panel['months'])!=70):
            raise ValueError('incompatible style publications')
        if 'quality' in self.pins:
            checked=self.r.json(self.pins['quality'])['dependencies']
            if any(checked.get(k)!=self.pins.get(k) for k in ('panel','finance','market','accounts','diagnostics')):
                raise ValueError('quality release covers different inputs')

    def month(self,m):
        if m not in self.panel['months']:
            raise ValueError('month outside frozen panel')
        return self.r.json(self.panel['months'][m])['outputs']

    def output(self,release,key):
        ref=self.r.json(self.pins[release])['outputs'][key]
        return self.r.file(ref)

    def results(self,release,key):
        names={'accounts':{'accounts','account_differences','models','paired_days','account_intervals'},
               'diagnostics':{'summary','tiers','correlations'},'market':{'packages','witnesses'}}
        if key not in names.get(release,set()):
            raise ValueError('unknown result table')
        with duckdb.connect() as con:
            return con.read_parquet(str(self.output(release,key))).df()

    def coverage(self,axis='month',denominator='all'):
        valid=('month','year','stage','april','kind','share_class','all')
        if axis not in valid or denominator not in ('all','price_volume'):
            raise ValueError('unsupported coverage dimension')
        group={'stage':3,'kind':5,'share_class':6}.get(axis,7)
        frames=[]
        with duckdb.connect() as con:
            for m in self.panel['months']:
                path=self.r.file(self.month(m)['coverage'])
                frame=con.execute('FROM read_parquet(?) WHERE denominator=? AND grouping_mask=?',
                                  [str(path),denominator,group]).df()
                if frame.empty and group==7:
                    frame=pd.DataFrame([dict.fromkeys(['rows',*COVERAGE_FIELDS],0)])
                frame['month']=m
                frames.append(frame)
        frame=pd.concat(frames,ignore_index=True)
        frame['year']=frame.month.str[:4]
        if axis=='april':
            frame=frame.loc[frame.month.str.endswith('-04')].copy()
            frame['april']=frame.year
        if axis=='all':
            frame['all']='全区间'
        grouped=frame.groupby(axis,as_index=False)[['rows',*COVERAGE_FIELDS]].sum()
        return grouped.melt(id_vars=[axis,'rows'],var_name='feature',value_name='finite').assign(
            fraction=lambda x:x.finite/x.rows.where(x.rows>0))

    def card(self,stock,day):
        stamp=date.fromisoformat(day)
        if not re.fullmatch(r'[0-9]{6}\.(?:SZ|SH)',stock):
            raise ValueError('证券代码须含交易所后缀')
        out=self.month(day[:7])
        with duckdb.connect() as con:
            frame=con.execute('FROM read_parquet(?) WHERE stock_code=? AND trade_date=?',
                              [str(self.r.file(out['raw_characteristics'])),stock,stamp]).df()
            if frame.empty:
                return None
            if len(frame)!=1:
                raise ValueError('ambiguous stock/date')
            raw=frame.iloc[0].to_dict()
            supplement=self.r.json(self.panel['dependencies']['sector'])
            path=self.r.file(supplement['outputs']['states'])
            sector=con.execute('''SELECT F081603B_project AS sector_reported_revenue_yoy,
                F081603B_project_status AS sector_reported_revenue_reason FROM read_parquet(?)
                WHERE security_id=? AND state_day=? AND epoch=?''',
                [str(path),raw['security_id'],raw['state_day'],raw['epoch']]).df()
            if len(sector):
                raw.update(sector.iloc[0].to_dict())
            native=self.r.json(supplement['dependencies']['parent_rules']['catalog'])
            raw['csmar_local_imported_at']=self.r.json(native['dependencies']['wide'])['entered_at']
            raw['historical_finance_receipt']=None
            dated=read(PROJECT_ROOT/'config/style_event_followthrough_v1.json')['verified_effective']
            raw['share_effective_day']=next((v['day'] for v in dated if v['stock_code']==stock and
                v['day']==day and pd.notna(raw['source_sha']) and v['source_sha']==raw['source_sha']),None)
            raw['financial_permitted_from']=(pd.Timestamp(raw['first_disclosure']).tz_localize('Asia/Shanghai')+
                                             pd.Timedelta(days=1)) if pd.notna(raw['first_disclosure']) else None
            meta=con.execute('FROM read_parquet(?) WHERE trade_date=?',[str(self.r.file(out['parameters'])),stamp]).df().iloc[0]
            ex=con.execute('FROM read_parquet(?) WHERE stock_code=? AND trade_date=?',
                           [str(self.r.file(out['style_exposures'])),stock,stamp]).df().iloc[0]
            measures=[]
            for f in FEATURES:
                n=int(meta['n_'+f])
                percentile=None
                if raw['price_volume_valid'] and pd.notna(raw[f]) and n:
                    percentile=con.execute(f"""SELECT (count_if({f}<?)+0.5*count_if({f}=?))/? FROM read_parquet(?)
                            WHERE trade_date=? AND price_volume_valid AND {f} IS NOT NULL""",
                            [raw[f],raw[f],n,str(self.r.file(out['raw_characteristics'])),stamp]).fetchall()[0][0]
                measures.append(dict(feature=f,raw=raw[f],reason=raw[f+'_reason'],style_z=ex[f],percentile=percentile,
                                     pool_n=n,low=meta['lo_'+f],high=meta['hi_'+f],mean=meta['mean_'+f],sd=meta['sd_'+f]))
            if pd.notna(raw['bp']):
                verified=common_value(raw['plain_close'],raw['total_shares'],raw['book_common'],0,
                                      rights=raw['single_common'],kind='bp')
                if abs(verified-raw['bp'])>1e-12:
                    raise ValueError('common-share denominator mismatch')
        return raw,pd.DataFrame(measures)

    def holdings(self,model,phase):
        if model not in ('R0','R1') or phase not in range(21):
            raise ValueError('invalid model or phase')
        with duckdb.connect() as con:
            return con.execute('FROM read_parquet(?) WHERE phase=? ORDER BY date,feature',
                               [str(self.output('accounts',model+'_exposure')),phase]).df()

    def paired_summary(self):
        comparison=self.r.json(self.r.json(self.pins['accounts'])['dependencies']['old_comparison'])
        with duckdb.connect() as con:
            return con.execute("SELECT * REPLACE('R1-R0' AS model) FROM read_parquet(?) WHERE model='B_250-A'",
                               [str(self.r.file(comparison['outputs']['models']))]).df()

    def reasons(self,month):
        with duckdb.connect() as con:
            return con.read_parquet(str(self.r.file(self.month(month)['reasons']))).df()

    def components(self,stock,day):
        result=self.card(stock,day)
        if result is None or pd.isna(result[0]['report_period']):
            return pd.DataFrame()
        row=result[0]
        stamp=pd.Timestamp(day,tz='Asia/Shanghai')+pd.Timedelta(hours=15,minutes=1)
        period=pd.Timestamp(row['report_period']).date()
        with SectorHistory(self.settings) as book:
            specs={s['id'].split('.')[-1]:s for s in book.lib.specs.values() if s['role']=='primary'}
            register_terms(book)
            issuer=book.lib.issuers([row['security_id']],str(period.replace(year=period.year-1,month=1,day=1)),str(period)).get(row['security_id'])
            parts=[]
            for name,spec in [('parent_roe_ttm',RECIPE),*((f,specs[col]) for f,col in FOUR.items())]:
                for term,p in dependencies(spec,period):
                    part=dict(feature=name,term=term,period=str(p),value_cny=None)
                    try:
                        if not issuer:
                            raise Unavailable('unverified_identity')
                        value=book.revision_term(issuer,term,p,stamp)
                        part.update(value_cny=float(value['value']),public_day=value['public_day'],
                                    version=value['version_path'],member=value['source_member'],offset=value['source_offset'])
                    except Unavailable as exc:
                        part['reason']=str(exc)
                    parts.append(part)
        return pd.DataFrame(parts)


def query_term(settings,security,term,period,day):
    """查询指定历史组成项。主报告的年龄门独立，允许查询已公开的更早组成期。"""
    stamp=(pd.Timestamp(date.fromisoformat(day),tz='Asia/Shanghai')+pd.Timedelta(hours=15,minutes=1)
           if re.fullmatch(r'\d{4}-\d{2}-\d{2}',day) else local_stamp(day))
    p=date.fromisoformat(period)
    with SectorHistory(settings) as book:
        register_terms(book)
        if term not in book.lib.policy['terms'] or stamp.date()>book.lib.through:
            raise ValueError('field or date outside registered history')
        issuer=book.lib.issuers([security],str(p),str(p)).get(security)
        if not issuer or not issuer.seen.date()<=stamp.date()<=issuer.last.date():
            raise ValueError('unverified identity or date')
        result=book.revision_term(issuer,term,p,stamp)
        return {k:v for k,v in result.items() if k!='final'}
