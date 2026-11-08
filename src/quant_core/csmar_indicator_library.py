"""Purpose-bound native-history lookup and a left-preserving adapter for frozen candidate keys."""
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

import duckdb
import pandas as pd

from .config import PROJECT_ROOT
from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_catalog import quoted
from .csmar_indicator_pit import (Unavailable, actual_release, compute, decimal_value, dependencies,
                                  field_value, subject_events)
from .csmar_library_release import RELEASE, bind, load_catalog, search
from .csmar_pit import parse_day
from .csmar_source import ANN, DETAIL
from .financial_factors import available_time
from .lake import sha256

PINS=PROJECT_ROOT/'config/csmar_indicator_dictionaries_v1.json'
META_COLS=['src_member','src_start']
EVENT_COLS='event_day original_notice_day before_yuan after_yuan state_role ReportObject SubjectType AccountingSubjectCode AccountingSubject CorrectionDescription link_status amount_status src_member src_start stated_period'.split()


def rows(con,sql,args):
    cursor=con.execute(sql,args)
    names=[r[0] for r in cursor.description]
    return [dict(zip(names,r)) for r in cursor.fetchall()]


def local_stamp(at):
    stamp=pd.Timestamp(at)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError('timezone-aware decision timestamp required')
    return stamp.tz_convert('Asia/Shanghai')


class IndicatorLibrary:
    def __init__(self,settings,ref=None):
        self.pinned_acceptance=read(RELEASE)['acceptance'] if ref is None else None
        self.reader,self.release,self.wide,values=load_catalog(settings,ref)
        self.policy=values['candidate_policy']
        self.catalog={r['id']:r for r in values['fields']}
        self.quality=values['quality']
        self.specs={s['id']:s for s in self.policy['candidates']}
        self.pins=read(PINS)
        self.rules=fingerprint(dict(candidate_policy=self.release['outputs']['candidate_policy']['sha256'],
                dictionaries=sha256(PINS),code={n:sha256(Path(__file__).with_name(n+'.py')) for n in
                ('csmar_indicator_library','csmar_indicator_pit','csmar_pit','financial_factors')}))
        self.trusted={}
        for table,d in self.wide['parts'].items():
            digests={h for p in d.values() for h in p['metadata']['des_sha256']}
            self.trusted[table]=(set(self.pins.get(table,[]))==digests and not any(p['rejected'] for p in d.values())
                                 and not any(r['table']==table for r in self.wide['failed']))
        self.con=duckdb.connect(config={'threads':2,'memory_limit':'1200MB'})
        try:
            bind(self.con,self.reader,self.wide)
            if self.release['events']:
                self.con.read_parquet(str(self.reader.file(self.release['events']))).create_view('event_rows')
            legacy=self.reader.json(self.wide['dependencies']['legacy'])
            self.official=self.reader.json(legacy['quality'])['official_regression_references']
            if legacy['dependencies']['official_cases']:
                self.reader.file(legacy['dependencies']['official_cases'])
            # The last observed correction announcement in each exported table bounds this batch.
            ds=[]
            for table in (ANN,DETAIL):
                if self.trusted.get(table):
                    d=self.con.execute(f'SELECT max(try_cast(DeclareDate AS DATE)) FROM {table}').fetchone()[0]
                    if d: ds.append(d)
            self.through=min(ds) if len(ds)==2 else None
        except BaseException:
            self.con.close()
            raise
        self.issuer=lru_cache(maxsize=12)(self._issuer)

    def __enter__(self):
        return self

    def __exit__(self,*unused):
        self.issuer.cache_clear()
        self.con.close()

    def find(self,text,limit=60):
        return search(self.catalog.values(),text,limit)

    def native_rows(self,table,symbol,start,end,limit=500,fields=None):
        """Source symbols here are exactly the unqualified native codes. All source roles survive."""
        if table not in self.quality or not 1<=limit<=5000:
            raise ValueError('invalid native table or row limit')
        header=self.quality[table]['fields']
        if fields is not None and (not fields or set(fields)-set(header)):
            raise ValueError('unknown or empty native projection')
        cols=list(fields) if fields is not None else list(header)
        cols+=META_COLS
        issuer='Symbol' if table in (ANN,DETAIL) else 'Stkcd'
        day=self.quality[table]['date_field']
        return rows(self.con,f"""SELECT {','.join(map(quoted,cols))} FROM {table} WHERE {issuer}=?
            AND {day} BETWEEN ? AND ? ORDER BY {day},src_member,src_start LIMIT ?""",[symbol,start,end,limit])

    def history(self,security,sid,start,end,limit=500):
        field=self.catalog[sid]
        table=field['source_table']
        identities=self.identities(security)
        results=[]
        for stock,_,_ in identities:
            cols=[c for c in ('Stkcd','Symbol','Accper','DeclareDate','CorrectionAccouPeri','Typrep','Source',
                               'Reptyp','DataSources','SubjectCode',field['field']) if c in self.quality[table]['fields']]
            results.extend(self.native_rows(table,stock[:6],start,end,limit,list(dict.fromkeys(cols))))
        day=self.quality[table]['date_field']
        results.sort(key=lambda r:(r.get(day) or '',r['src_member'],r['src_start']))
        members={r['src_member'] for r in results[:limit]}
        source_exports={a['sha256']:self.wide['dependencies']['exports'][a['sha256']]
                        for a in self.wide['dependencies']['registry']['inputs']
                        if any(m['sha256'] in members for m in a['members'])}
        return dict(version=self.release['id'],id=sid,purpose=field['current_use'],
                    accounting_dates=[start,end],source_exports=source_exports,imported_at=self.wide['entered_at'],
                    history_admission=field['history_status'],blocked_reason=field['block_reason'],
                    rows=results[:limit],identity_count=len(identities))

    def identities(self,security):
        return self.con.execute("""SELECT f.stock_code,min(f.first_observed),max(f.last_observed)
            FROM frozen_scope f JOIN identity_map i ON left(f.stock_code,6)=i.symbol AND f.security_id=i.security_id
            WHERE f.security_id=? GROUP BY 1 ORDER BY 1""",[security]).fetchall()

    def _issuer(self,security):
        batch=self.issuers([security])
        if security not in batch:
            raise Unavailable('ambiguous_or_absent_frozen_identity')
        return batch[security]

    def issuers(self,securities,start=None,end=None):
        """Project only selected native columns, one query per table for a bounded group of issuers."""
        result={}
        found=defaultdict(list)
        for sec,stock,seen,last in self.con.execute("""SELECT f.security_id,f.stock_code,
            min(first_observed),max(last_observed) FROM frozen_scope f JOIN identity_map i
            ON left(f.stock_code,6)=i.symbol AND f.security_id=i.security_id
            WHERE f.security_id IN (SELECT unnest(?)) GROUP BY 1,2""",[list(securities)]).fetchall():
            found[sec].append((stock,seen,last))
        symbols={}
        for sec,identities in found.items():
            if len(identities)==1:
                stock,seen,last=identities[0]
                result[sec]=Issuer(self,sec,stock,seen,last)
                symbols[stock[:6]]=result[sec]
        if not result:
            return result
        selected=defaultdict(set)
        for t,f,_ in self.policy['terms'].values():
            selected[t].update([f,'IfCorrect','DeclareDate','Typrep'])
        for sid in self.specs:
            _,t,f=sid.split('.')
            selected[t].update([f,'Source','Typrep'])
        selected['IAR_Rept'].update(['Annodt','Reptyp','Sctcd'])
        selected['IAR_Forecdt'].update(['Actudt','Sctcd'])
        for t,columns in selected.items():
            if t not in self.quality:
                continue
            cols=['Stkcd','Accper',*sorted(columns & self.quality[t]['fields'].keys()),*META_COLS]
            # Keep older disclosure dates so staleness and no disclosure remain distinguishable.
            bounded=start is not None and not t.startswith('IAR_')
            extra=' AND Accper BETWEEN ? AND ?' if bounded else ''
            params=[list(symbols)]+([start,end] if bounded else [])
            for row in rows(self.con,f"SELECT {','.join(map(quoted,cols))} FROM {t} WHERE Stkcd IN (SELECT unnest(?)){extra}",params):
                period=parse_day(row['Accper'])
                if period:
                    symbols[row['Stkcd']].data[t][period].append(row)
        if self.release['events']:
            extra=' AND stated_period BETWEEN ? AND ?' if start else ''
            params=[list(result)]+([start,end] if start else [])
            for row in rows(self.con,f"SELECT security_id,{','.join(EVENT_COLS)} FROM event_rows WHERE security_id IN (SELECT unnest(?)){extra}",params):
                result[row['security_id']].events[row['stated_period']].append(row)
        for issuer in result.values():
            issuer.index_dates()
        return result

    def features(self,candidates,ids,*,purpose):
        """Input order and duplicates are preserved. Labels and future pool membership are not inputs."""
        return list(self.iter_features(candidates,ids,purpose=purpose))

    def iter_features(self,candidates,ids,*,purpose):
        if purpose!='supplier_supported_historical_exploration' or not ids or len(ids)!=len(set(ids)):
            raise ValueError('explicit exploration purpose and distinct candidate IDs required')
        if set(ids)-self.specs.keys():
            raise ValueError('requested ID outside the frozen financial feature set')
        if self.pinned_acceptance:
            evidence=self.reader.json(self.pinned_acceptance)['dependencies']
            if evidence['engine']!=self.rules or evidence['catalog']!=read(RELEASE)['catalog']:
                raise ValueError('accepted release and historical rule hashes differ')
        from itertools import batched
        for group in batched(candidates,48):
            stamps=[local_stamp(k['decision_at']) for k in group]
            start=str((min(stamps)-pd.Timedelta(days=750)).date())
            end=str(max(stamps).date())
            issuers=self.issuers({k['security_id'] for k in group},start,end)
            yield from self._feature_group(group,stamps,issuers,ids,purpose)

    def _feature_group(self,group,stamps,issuers,ids,purpose):
        for key,stamp in zip(group,stamps,strict=True):
            for sid in ids:
                fact=dict(security_id=key['security_id'],decision_at=stamp.isoformat(),id=sid,
                          feature_set=self.policy['version'],rule_hash=self.rules,data_version=self.release['id'],purpose=purpose,
                          value=None,evidence_level=None,time_evidence='historical_reconstruction',
                          period=None,reason=None,components=[])
                try:
                    if key['security_id'] not in issuers:
                        raise Unavailable('ambiguous_or_absent_frozen_identity')
                    issuers[key['security_id']].feature(self.specs[sid],stamp,fact)
                except Unavailable as exc:
                    fact['reason']=str(exc)
                yield fact


class Issuer:
    def __init__(self,lib,security,stock,seen,last):
        self.lib,self.security,self.seen,self.last=lib,security,seen,last
        self.data=defaultdict(lambda:defaultdict(list))
        self.events=defaultdict(list)
        self.region={'SH':'1','SZ':'2'}.get(stock.split('.')[-1])
        self.facts={}
        self.latest={}

    def index_dates(self):
        self.public={}
        for period in self.data['IAR_Rept'].keys() | self.data['IAR_Forecdt'].keys():
            normal=self.data['IAR_Rept'][period] if self.lib.trusted.get('IAR_Rept') else []
            schedule=self.data['IAR_Forecdt'][period] if self.lib.trusted.get('IAR_Forecdt') else []
            day,reason,evidence=actual_release(period,self.region,normal,schedule)
            if day:
                self.public[period]=(day,reason,evidence)

    def term(self,key,period,stamp):
        token=(key,period,stamp)
        if token in self.facts:
            return self.facts[token]
        lib=self.lib
        t,code,name=info=lib.policy['terms'][key]
        if not lib.trusted.get(t) or not all(lib.trusted.get(n) for n in (ANN,DETAIL)):
            raise Unavailable('unreviewed_source_dictionary_or_incomplete_table')
        first,reason,evidence=self.public.get(period,(None,'missing_actual_dependency_date',[]))
        if reason:
            raise Unavailable(reason)
        if available_time(first)>stamp:
            raise Unavailable('dependency_not_yet_disclosed')
        # Source=1 in FI identifies IPO statements. Ordinary report dates cannot date those inputs.
        if not lib.trusted.get('FI_T1') or not any(r['Source']=='0' and r['Typrep']=='A' for r in self.data['FI_T1'][period]):
            raise Unavailable('missing_periodic_source_or_IPO_only')
        candidates=[r for r in self.data[t][period] if r['Typrep']=='A']
        if len(candidates)!=1:
            raise Unavailable('missing_or_conflicting_statement_scope')
        r=candidates[0]
        q=(period.month+2)//3
        changes=subject_events(self.events[period],t,code,name,first)
        value=field_value(r,key,info,period,stamp,first,changes,lib.official.get(f'{self.security}/{period.year}q{q}',[]))
        value['date_sources']=evidence
        self.facts[token]=value
        return value

    def feature(self,spec,stamp,fact):
        lib=self.lib
        _,t,field=spec['id'].split('.')
        if spec.get('hold'):
            raise Unavailable(spec['hold'])
        if not lib.trusted.get(t):
            raise Unavailable('unreviewed_indicator_dictionary_or_incomplete_table')
        if self.seen is None or self.last is None or not self.seen.date()<=stamp.date()<=self.last.date():
            raise Unavailable('outside_frozen_identity_observation_span')
        if not lib.through or stamp.date()>lib.through:
            raise Unavailable('beyond_exported_correction_window')
        if stamp not in self.latest:
            eligible=[p for p,(day,_,_) in self.public.items() if day<stamp.date() and
                      p.isoformat()>=lib.policy['first_period']]
            self.latest[stamp]=max(eligible,default=None)
        p=self.latest[stamp]
        if p is None:
            raise Unavailable('no_quarter_disclosed_by_decision')
        first,reason,evidence=self.public[p]
        fact.update(period=str(p),first_disclosure=str(first),publication_sources=evidence,age_days=(stamp.date()-p).days)
        if reason:
            raise Unavailable(reason)
        if fact['age_days']>lib.policy['max_quarter_age_days']:
            raise Unavailable('stale_report')
        all_rows=self.data[t][p]
        current=[r for r in all_rows if r.get('Source')=='0' and r.get('Typrep')=='A']
        if len(current)!=1:
            raise Unavailable('missing_periodic_source_or_IPO_only' if not current else 'conflicting_supplier_indicator_rows')
        native=current[0]
        fact['native_locator']=dict(member=native['src_member'],offset=native['src_start'],field=field)
        observed=decimal_value(native[field])
        if observed is None and native[field] is not None:
            raise Unavailable('invalid_native_numeric')
        inputs=[]
        for term,period in dependencies(spec,p):
            try:
                inputs.append(self.term(term,period,stamp))
            except Unavailable:
                fact['missing_component']=dict(term=term,period=str(period))
                raise
        try:
            final=compute(spec,p,[x['final'] for x in inputs])
        except Unavailable:
            final=None
        if observed is None and final is not None:
            raise Unavailable('native_missing_despite_computable_inputs')
        if observed is not None and (final is None or abs(final-observed)>decimal_value(lib.policy['tolerance'])):
            raise Unavailable('native_definition_or_value_disagrees')
        calculated=compute(spec,p,[x['value'] for x in inputs])
        changed=any(x['version_path']=='supplier_supported_reconstruction' for x in inputs)
        fact.update(value=float(calculated if changed else observed),reason=None,evidence_level='supplier_supported',
                    calculation='reconstructed_from_dated_inputs' if changed else 'direct_supplier_no_observed_revision',
                    value_id=spec['id']+'.reconstructed.v1' if changed else spec['id'],
                    last_public_day=max([str(first)]+[x['public_day'] for x in inputs]),
                    components=[{k:(str(v) if k=='value' else v) for k,v in x.items() if k!='final'} for x in inputs])
