"""A signed-by-hash research scope decision, with local private evidence. No prediction entry point."""
from collections import Counter
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
import time
import uuid

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .financial_balance_evidence import CAMPAIGN, LOCATORS, build_cases
from .financial_balance_facts import contract
from .financial_balance_impact import trace_panel
from .financial_balance_probe import POLICY,tasks
from .financial_balance_trace import exposure_events
from .financial_balance_validation import identical_keys, protect, verify_changes
from .financial_filing_subjects import read
from .financial_repair_audit import BASE
from .financial_repair_experiment import RELEASE
from .financial_repair_quarantine import KNOWN_RELEASE
from .lake import json_new, parquet_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .reference_quality import read_raw
from .replay_inputs import FrozenReader


SCHEMA='84f164d0c8d35d8654e5f2c846e01712ec0e6f74defb33afdda2c070d88d350b'


def observations(settings,path):
    rec=read(path); plan=tasks(read(POLICY))
    if rec['dependencies']['policy']!=sha256(POLICY) or rec['dependencies']['plan']!=fingerprint(plan):
        raise ValueError('unbound probes')
    reader=FrozenReader(replace(settings,warehouse=path.parent))
    report=reader.json(rec['collection'])
    if [t['task'] for t in report['results']]!=plan: raise ValueError('wrong observation plan')
    out=[]
    for row in report['results']:
        frame,meta=read_raw(reader,row['record'])
        if meta['params']!=row['task']['params'] or meta['method']!=row['task']['method'] or row['status'] not in ('OK','EMPTY'):
            raise ValueError('probe provenance mismatch')
        subset=[c for c in ('symbol','quarter','date','if_adjusted','bs_total_assets') if c in frame]
        observed=frame[subset].to_dict('records')
        if row['task']['method']=='get_fina_reports':
            params=row['task']['params']
            cutoff=datetime.strptime(params['date'],'%Y%m%d').date()
            if any(r['symbol']!=params['symbol'] or r['quarter']!=params['start_quarter'] or
                   datetime.strptime(str(r['date']),'%Y%m%d').date()>cutoff for r in observed):
                raise ValueError('unexpected issuer, period or post-cutoff row in live response')
        out.append(dict(task=row['task'],columns=list(frame),rows=len(frame),records=observed,
                        fetched_at=meta['fetched_at'],raw=row['record']))
    return out,dict(business=len(plan),http_transfers=len(report['network_transfers']),
        response_bytes=sum(r['response_body_bytes'] for r in report['network_transfers']),elapsed_seconds=report['elapsed_seconds'])


def cutoff_decision(obs,facts,cases,gate):
    reports=[o for o in obs if o['task']['method']=='get_fina_reports' and o['rows']]
    from .financial_fields import NATIVE
    if not reports or any('bs_total_assets' not in o['columns'] for o in reports) or NATIVE['total_assets']!='bs_total_assets':
        raise ValueError('source changed or not observed')
    # Bind this decision to the actual full schema reviewed, not to a guess based on column names.
    schemas={fingerprint(sorted(o['columns'])) for o in reports}
    if schemas!={SCHEMA}: raise ValueError('source schema changed: a new capability review is required')
    def values(code,q,day,latest):
        groups=[o for o in obs if o['task']['method']=='get_fina_reports' and
            (o['task']['params']['symbol'],o['task']['params']['start_quarter'],o['task']['params']['date'],
             o['task']['params']['is_latest'])==(code,q,day,latest)]
        if len(groups)!=1: raise ValueError('missing targeted observation')
        return [r['bs_total_assets'] for r in groups[0]['records']]
    def doc(code,role):
        ans={float(f['amount_cny']) for f in facts if f['security_id']==code and f['role']==role and
             (contract(f) if role!='adjusted_next_opening' else f['balance_date']==str(int(f['period'][:4])+1)+'-01-01')}
        if len(ans)!=1: raise ValueError('missing or ambiguous role evidence')
        return ans.pop()
    a,b='002317.SZ','601330.SH'
    a_end,a_start=doc(a,'original_close'),doc(a,'adjusted_next_opening')
    b_orig,b_end,b_start=(doc(b,k) for k in ('original_close','restated_close','adjusted_next_opening'))
    if not (a_end!=a_start and len({b_orig,b_end,b_start})==3 and values(a,'2020q4','20210426',False)==[] and
            all(values(a,'2020q4','20210427',l)==[a_start] for l in (False,True)) and
            set(values(a,'2020q4','20220426',False))=={a_start} and values(a,'2020q4','20220426',True)==[a_start] and
            values(b,'2018q4','20190328',False)==[b_orig] and
            set(values(b,'2018q4','20190430',False))=={b_orig,b_start} and values(b,'2018q4','20190430',True)==[b_start]):
        raise ValueError('contradictory or new source behavior: do not publish frozen decision')
    if gate['status']!='blocked' or not gate['reasons']: raise ValueError('revisit quality scope')
    return dict(route='C',broad_supplier_abc=False,restricted_supplier_abc=False,raw_quality='not independently established',
        permitted=['raw_archive','source_diagnostics','strict_v3_within_its_existing_field_and_time_admission'],
        diagnostic_reconstruction='never a training release', gate=gate, new_independent_samples=0,
        next='price_volume_predecision_incremental_snapshot_and_actual_prospective_prediction')


def plain(v):
    if isinstance(v,list): return [plain(x) for x in v]
    if isinstance(v,dict): return {k:plain(x) for k,x in v.items()}
    if pd.isna(v): return None
    if isinstance(v,(date,datetime)): return v.isoformat()
    return v.item() if hasattr(v,'item') else v


def publish(settings,probe_path,originals_path):
    start=time.monotonic()
    reader=FrozenReader(settings); p=read(POLICY); v=read(RELEASE); prev=read(BASE); k=read(KNOWN_RELEASE)
    previous=reader.json(k['manifest']); tested=reader.json(v['acceptance'])
    protected=reader.json(k['tested_gate_execution'])
    if protected['status']!='blocked' or protected['supervised_inputs_opened'] or any(
            protected[x]!='not_run' for x in ('training','prediction','evaluation','portfolio')):
        raise ValueError('unexpected frozen experiment state')
    deps=dict(protocol=sha256(POLICY),locators=sha256(LOCATORS),campaign=read(CAMPAIGN)['campaign'],
              previous=k['manifest'],acceptance=v['acceptance'],engine_rejection=k['tested_gate_execution'],
              exploration_core=prev['core'],exploration_panel=prev['dataset'],probe=file_reference(settings,probe_path),
              originals=file_reference(settings,originals_path),implementations={n:sha256(Path(__file__).with_name(n))
              for n in ('financial_balance_scope.py','financial_balance_probe.py','financial_balance_originals.py',
                        'financial_balance_facts.py','financial_balance_evidence.py','financial_balance_trace.py','financial_balance_impact.py',
                        'financial_balance_validation.py','financial_exploration_dataset.py','financial_factors.py')})
    root=settings.reports/'financial_balance_scope_v1'/fingerprint(deps)
    dest=root/'manifest.json'
    with exclusive_file_lock(root/'build.lock'):
        obs,resources=observations(settings,reader.file(deps['probe']))
        original=reader.json(deps['originals'])
        if original['policy']!=sha256(POLICY): raise ValueError('wrong original plan')
        if dest.exists():
            m=read(dest)
            if m['dependencies']!=deps: raise ValueError('changed release binding')
            for ref in m['outputs'].values(): reader.file(ref)
            return dest
        cases,facts,checks=build_cases(reader,v,tested,original)
        decision=cutoff_decision(obs,facts,cases,tested['model_gate'])
        folder=root/('run-'+uuid.uuid4().hex[:12]); folder.mkdir()
        refs={}; stats={}; independent={}
        def output(name,data):
            path=folder/(name+'.json');json_new(path,plain(data));refs[name]=file_reference(settings,path)
        with duckdb.connect(config={'threads':3,'memory_limit':'2GB'}) as con:
            protected_hashes=protect(reader,prev,v,previous['dependencies'])
            identical_keys(con,reader,reader.json(prev['dataset']),reader.json(previous['dependencies']['dataset']))
            for lane,core_ref,panel_ref in (('exploration_v1',prev['core'],prev['dataset']),
                    ('known_holds_v2',previous['dependencies']['core'],previous['dependencies']['dataset'])):
                core=reader.json(core_ref); mart=reader.json(panel_ref)
                field=reader.file(core['outputs']['field_events'])
                target=sorted({c['security_id'] for c in cases}|{c[0] for c in p['controls']})
                if lane=='known_holds_v2':
                    con.read_parquet(str(field)).create_view('fields',replace=True)
                    raw=con.execute("""SELECT security_id,report_period,day,native_value,supplier_flags,supplier_versions,
                        retrieved_at,same_day_conflict,field_guard FROM fields WHERE security_id IN (SELECT unnest(?))
                        AND field='total_assets' AND right(report_period,1)='4' AND supplier_versions IS NOT NULL
                        ORDER BY security_id,report_period,day""",[target]).fetchdf()
                    needed={(c['security_id'],c['period']) for c in cases}|{(c[0],c[1]) for c in p['controls']}
                    raw=raw[[ (s,q) in needed for s,q in zip(raw.security_id,raw.report_period)]]
                    path=folder/'supplier_versions.parquet';parquet_new(raw,path);refs['supplier_versions']=file_reference(settings,path)
                    for c in checks:
                        f=c.get('fact')
                        if not f: continue
                        window=raw[(raw.security_id==f['security_id'])&(raw.report_period==f['period'])&
                                   (raw.day.dt.strftime('%Y-%m-%d')<=f['day'])]
                        latest=window.tail(1)
                        native=None if latest.empty else latest.native_value.iloc[0]
                        same=window[window.day.dt.strftime('%Y-%m-%d')==f['day']]
                        from .financial_balance_trace import materially_different
                        c.update(supplier_day=None if latest.empty else str(latest.day.iloc[0].date()),
                            supplier_value=native,supplier_same_day_versions=[] if same.empty else list(same.supplier_versions.iloc[0]),
                            comparison='unresolved_scope_or_currency' if not contract(f) else 'supplier_absent' if pd.isna(native)
                            else 'material_difference' if materially_different(float(native),f) else 'compatible_at_print_precision')
                events,audit=exposure_events(con,field,cases,facts)
                path=folder/(lane+'_events.parquet');parquet_new(events,path);refs[lane+'_events']=file_reference(settings,path)
                result=trace_panel(con,reader,mart,events)
                independent[lane]=verify_changes(con,field,facts,result['changed_keys'])
                asset_cases={c['security_id']:c for c in cases if c['field']=='total_assets'}
                if len(asset_cases)!=sum(c['field']=='total_assets' for c in cases):
                    raise ValueError('multiple target periods per issuer require separate case attribution')
                # One asset case per affected issuer in this frozen set. Unchanged flows stay in the case ledger.
                breakdown=[]
                for key,row in asset_cases.items():
                    trace=[r for r in audit if r['security_id']==key and r['period']==row['period']]
                    series=[r for r in result['issuer_month'] if r['security_id']==key]
                    for yearq in sorted({t['month'][:4]+'q'+str((int(t['month'][5:])-1)//3+1) for t in series}):
                        group=[t for t in series if t['month'][:4]+'q'+str((int(t['month'][5:])-1)//3+1)==yearq]
                        breakdown.append(dict(security_id=key,period=row['period'],filing_period=row['filing_period'],
                            main_column=row['column'],source_class=row['source_class'],signal_quarter=yearq,
                            **{k:sum(int(u[k]) for u in group) for k in ('candidates','b_selected','b_prior_pattern','b_held',
                                    'profit_used_valid','cash_used_valid','profit_required_held','cash_required_held',
                                    'profit_changed_value','cash_changed_value','profit_restored','cash_restored','changed_either')}))
                    for t in trace: t['source_class']=row['source_class']
                output(lane+'_case_quarters',breakdown)
                stats[lane]=result.pop('summary')
                output(lane+'_raw_audit',audit)
                for name,values in result.items(): output(lane+'_'+name,values)
        if stats['exploration_v1']['candidates']!=stats['known_holds_v2']['candidates'] or stats['known_holds_v2']['candidates']!=previous['coverage']['candidates']:
            raise ValueError('changed frozen candidate universe')
        output('cases',cases);output('field_sources',facts);output('controls_and_first_originals',checks);output('probe_observations',obs)
        reader.confirm_unchanged()
        json_new(dest,dict(kind='financial_balance_scope_v1',dependencies=deps,outputs=refs,scope=decision,
            source_classes=dict(Counter(c['source_class'] for c in cases)),facts=len(facts),impact=stats,
            previous_files_verified=protected_hashes,independent_recomputation=independent,
            resources=dict(successful_probe=resources,final_original_attempt=original['metrics'],elapsed_seconds=round(time.monotonic()-start,2),
                           output_bytes_before_manifest=sum(i.stat().st_size for i in folder.iterdir())),
            actual_abc={x:protected[x] for x in ('training','prediction','evaluation','portfolio','supervised_inputs_opened')},
            new_model_inputs=0,production_writes=0))
    return dest
