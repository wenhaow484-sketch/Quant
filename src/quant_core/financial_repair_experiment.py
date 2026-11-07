"""Verified-release-only static A/B/C runner. No label or account inputs are opened above the gate."""
from pathlib import Path
import tempfile

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .experiment_plan import BASE_FEATURES,ModelSpec,load_plan
from .experiment_samples import KEYS
from .financial_exploration import PLAN,PAIR
from .financial_exploration_experiment import impact_sample
from .financial_filing_subjects import read
from .financial_repair_audit import POLICY,BASE
from .financial_repair_validation import recompute
from .lake import sha256,json_new,parquet_new
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader

RELEASE=PROJECT_ROOT/'config/financial_repair_release_v2.json'


def attach_finance(base,financial,cell,delay):
    if cell not in ('A','B','C'):
        raise ValueError('unknown cell')
    prefix='delay4' if delay else 'supplier'
    cols=[prefix+'_profit',prefix+'_cash']
    merged=base.merge(financial[KEYS+['feature_available_at',*cols]],on=KEYS+['feature_available_at'],
                      how='outer',validate='one_to_one',indicator=True,sort=False)
    if len(base)!=len(merged) or not merged.pop('_merge').eq('both').all():
        raise ValueError('financial and frozen price-volume keys / signal clocks differ')
    # pandas outer join may sort the keys. Re-establish the exact pre-join input order for XGBoost.
    merged=merged.set_index(KEYS).loc[pd.MultiIndex.from_frame(base[KEYS])].reset_index()
    if not merged[KEYS].equals(base[KEYS].reset_index(drop=True)):
        raise ValueError('candidate order changed')
    for name,flag,k in zip(PAIR,('profit_available','cash_available'),cols):
        if cell=='B':
            merged[name]=merged[k]
        if cell=='C':
            merged[flag]=merged[k].notna().astype('int8')
    return merged.drop(columns=cols)


def verify_release(settings):
    release=read(RELEASE); policy=read(PLAN);reader=FrozenReader(settings)
    if release['protocol_sha256']!=sha256(POLICY) or release['baseline']!=read(BASE)['quality']:
        raise ValueError('unpinned financial release')
    accept=reader.json(release['acceptance'])
    if accept['kind']!='financial_repair_acceptance_v2' or any(accept['dependencies'][k]!=release[k] for k in
            ('development','holdout','holdout_frame','core','dataset','impact')):
        raise ValueError('acceptance does not cover selected dataset')
    dev,hold=(reader.json(release[k]) for k in ('development','holdout'))
    frame=reader.json(release['holdout_frame']);core=reader.json(release['core']);mart=reader.json(release['dataset'])
    audit=reader.json(release['holdout_audit'])
    if not (frame['dependencies']['development']==release['development'] and hold['dependencies']['frame']==release['holdout_frame']
            and audit['dependencies']['frame']==release['holdout_frame'] and hold['dependencies']['audit']==release['holdout_audit']
            and dev['dependencies']['audit']==read(BASE)['audit'] and core['dependencies']['samples']==[release['development']]
            and mart['dependencies']['core']==release['core'] and frame['dependencies']['repair_protocol']==sha256(POLICY)
            and accept['dependencies']['protocol']==sha256(POLICY) and len(mart['months'])==70):
        raise ValueError('wrong frame, quality or component lineage')
    decisions={k:recompute(reader,v,policy['quality_gate']) for k,v in [('development',dev),('holdout',hold)]}
    for ref in [*frame['outputs'].values(),*core['outputs'].values(),*mart['months'].values(),
                *mart['outputs'].values(),*accept['outputs'].values(),accept['dependencies']['original_vs_update']]:
        reader.file(ref)
    reasons=[a+':'+s for a,v in decisions.items() for s in v['reasons']]
    if any(x['early_equal'] for x in accept['frozen_pressure']):
        reasons.append('critical_early_value')
    if reasons!=accept['model_gate']['reasons'] or decisions!=accept['decisions'] or (
            bool(reasons)!=(accept['model_gate']['status']=='blocked')):
        raise ValueError('manifest status disagrees with recomputed gates')
    if not reasons:
        for audit_doc in (audit,reader.json(read(BASE)['audit'])):
            for ref in audit_doc['packages']:
                obs=reader.json(ref)
                for cat in obs['inventory']:
                    reader.file(cat)
                for d in obs['documents']:
                    it=d['item']
                    if it.get('sha256'):
                        reader.file(dict(path=it['file'],sha256=it['sha256']))
    return release,reader,mart,reasons


def paired_reports(settings,reader,refs,directory):
    """All dates, yearly market states, 21 phases, paired selections, signed attribution tails."""
    out={}
    def store(name,df):
        path=directory/(name+'.parquet');parquet_new(df,path);out[name]=file_reference(settings,path)
    with duckdb.connect() as con:
        def table(man,name):
            return con.read_parquet(str(reader.file(man['outputs'][name+'.parquet']))).df()
        for left,right in [('B','A'),('C','A'),('B','C')]:
            m,n=reader.json(refs[left]),reader.json(refs[right])
            if any(m[k]!=n[k] for k in ('sample_hashes','sample_counts','backtest_dates','backtest_contract','versions')):
                raise ValueError('not a paired experiment')
            label=left+'-minus-'+right
            daily=[]; phases=[]; lots=[]; sels=[]
            for rpt in (m,n):
                name=rpt['model_name']
                a=table(rpt,'daily_metrics');daily.append(a[a.model.eq(name)])
                phases.append(table(rpt,'phase_metrics'))
                l=table(rpt,'trade_attribution')
                # Open terminal marks are already in NAV; do not call unrealized P&L a realized contribution.
                lots.append(l.loc[l.sale_date.notna()].groupby(['phase','security_id','signal_date'],as_index=False).net_pnl.sum())
                b=table(rpt,'selections');sels.append(b[b.model.eq(name)][['stage','trade_date','security_id']])
            keys=['stage','trade_date','decision_year','environment']
            d=daily[0].merge(daily[1],on=keys,how='outer',validate='one_to_one',indicator=True,suffixes=('_left','_right'))
            if not d.pop('_merge').eq('both').all():
                raise ValueError('unpaired diagnostic dates')
            fields=[c[:-5] for c in d if c.endswith('_left') and c[:-5]+'_right' in d
                    and pd.api.types.is_numeric_dtype(d[c])]
            for k in fields:
                d[k+'_delta']=d[k+'_left']-d[k+'_right']
            store(label+'_daily',d)
            yearly=d.groupby(['stage','decision_year'])
            numeric=[k+s for k in fields for s in ('_left','_right','_delta')]
            store(label+'_years',yearly[numeric].mean().join(yearly.size().rename('dates')).reset_index())
            store(label+'_year_market',d.groupby(['stage','decision_year','environment'],dropna=False)[[k+'_delta' for k in fields]].mean().reset_index())
            s=sels[0].merge(sels[1],on=['stage','trade_date','security_id'],how='outer',indicator='selection')
            store(label+'_top4',s)
            ph=phases[0].merge(phases[1],on='phase',validate='one_to_one',suffixes=('_left','_right'))
            if set(ph.phase)!=set(range(21)):
                raise ValueError('incomplete phase accounts')
            ph['return_delta']=ph.total_return_left-ph.total_return_right
            store(label+'_phases',ph)
            lot=lots[0].merge(lots[1],on=['phase','security_id','signal_date'],how='outer',suffixes=('_left','_right'))
            # Missing a trade in one otherwise reconciled account contributes zero to the *paired P&L*.
            lot['realized_account_contribution']=lot.net_pnl_left.fillna(0)-lot.net_pnl_right.fillna(0)
            store(label+'_contributions',lot)
            # Leave out each largest absolute issuer/event contribution separately (both signs, all phases).
            stress=[]
            for phase,g in lot.groupby('phase'):
                for axis in (['security_id'],['security_id','signal_date']):
                    sums=g.groupby(axis,as_index=False).realized_account_contribution.sum()
                    biggest=sums.realized_account_contribution.abs().max()
                    for row in sums[sums.realized_account_contribution.abs()==biggest].to_dict('records'):
                        stress.append(row|dict(phase=phase,unit='+'.join(axis),total=g.realized_account_contribution.sum(),
                            remaining=g.realized_account_contribution.sum()-row['realized_account_contribution'],
                            scope='closed lots at fixed historical holdings; not a refitted or rebalanced account'))
            store(label+'_leave_largest_contribution',pd.DataFrame(stress))
            tails=impact_sample(lot,'realized_account_contribution')
            store(label+'_loss_concentration',lot.groupby('phase').agg(
                worst=('realized_account_contribution','min'),absolute_total=('realized_account_contribution',lambda x:x.abs().sum()),
                largest_abs=('realized_account_contribution',lambda x:x.abs().max())).reset_index())
            parts=[]
            for filename,ref in m['outputs'].items():
                if filename.startswith('predictions_'):
                    x=con.read_parquet(str(reader.file(ref))).df()
                    y=con.read_parquet(str(reader.file(n['outputs'][filename]))).df()
                    z=x.merge(y,on=KEYS+['stage'],validate='one_to_one',how='outer',indicator=True,suffixes=('_left','_right'))
                    if not z.pop('_merge').eq('both').all():
                        raise ValueError('prediction pool differs')
                    z['paired_prediction_change']=z.score_left-z.score_right
                    parts.extend(impact_sample(z,'paired_prediction_change'))
            pred=pd.DataFrame(parts)
            if not pred.empty:
                tails.extend(impact_sample(pred.reset_index(drop=True),'paired_prediction_change'))
            store(label+'_impact_both_signs',pd.DataFrame(tails))
    return out


def run_release(settings):
    release,reader,mart,reasons=verify_release(settings)
    from .experiment_runner import IMPLEMENTATION_FILES
    static=PROJECT_ROOT/read(PLAN)['model_baseline']
    if sha256(static)!=read(reader.file(read(BASE)['frame']))['dependencies']['model_plan']:
        raise ValueError('price volume experiment plan changed')
    deps=dict(release=sha256(RELEASE),acceptance=release['acceptance'],dataset=release['dataset'],static_plan=sha256(static),
        protocol=sha256(POLICY),runner=sha256(__file__),engine={n:sha256(Path(__file__).with_name(n)) for n in IMPLEMENTATION_FILES})
    root=settings.reports/'financial_static_abc_v2'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True);receipt=root/'run.json'
    with exclusive_file_lock(root/'run.lock'):
        if receipt.exists():
            existing=read(receipt)
            if existing['dependencies']!=deps:
                raise ValueError('restart dependencies changed')
            for reference in existing.get('outputs',{}).values():
                reader.file(reference)
            return existing
        status=dict(kind='financial_static_abc_v2',dependencies=deps,input_manifest='verified',quality_reasons=reasons,
            training='not_run',prediction='not_run',evaluation='not_run',portfolio='not_run',results_use='exploratory')
        if reasons:
            status.update(status='blocked',supervised_inputs_opened=False)
            json_new(receipt,status)
            return status
        from .experiment_features import feature_partition
        from .experiment_inputs import ExperimentInputs,require_registered
        from .experiment_runner import run_one,read_month,baseline_design_matches
        plan=load_plan(static)
        if plan.schema_version!=1 or plan.training['rounds']!=120 or tuple(plan.phases)!=tuple(range(21)) or plan.backtest.max_positions!=4:
            raise ValueError('not frozen static Top4/21 plan')
        bundle=ExperimentInputs(settings,plan);registration=require_registered(settings,plan)
        if not baseline_design_matches(bundle):
            raise ValueError('frozen XGBoost training or clock mismatch')
        parts={q:feature_partition(bundle,q)[1] for q in bundle.selected_periods}
        outputs={};by_delay={}
        for name,delay in [('normal',False),('delay4',True)]:
            refs={};parent=None
            for cell,features in [('A',BASE_FEATURES),('B',BASE_FEATURES+PAIR),('C',BASE_FEATURES+('profit_available','cash_available'))]:
                checkpoint=root/(name+'-'+cell+'-completed.json')
                descriptor=dict(dependencies=deps,delay_days=4 if delay else 1,cell=cell,
                    features=list(features),parent=None if parent is None else parent['_reference'])
                if delay and cell=='A':
                    ref=by_delay['normal']['A']
                elif checkpoint.exists():
                    completed=read(checkpoint)
                    if completed['descriptor']!=descriptor:
                        raise ValueError('checkpoint belongs to a different design')
                    ref=completed['experiment'];prior=reader.json(ref)
                    if prior.get('kind')!='financial_static_cell_v2' or prior['status']!='complete' or prior['feature_audit']!=release['acceptance']:
                        raise ValueError('incomplete or unrelated cell')
                    for artifact in prior['outputs'].values():
                        reader.file(artifact)
                else:
                    def load(con,bundle,q,part):
                        frame=read_month(con,bundle,q,part)
                        finance=con.read_parquet(str(reader.file(mart['months'][q]))).df()
                        return attach_finance(frame,finance,cell,delay)
                    model=ModelSpec('M0' if cell=='A' else cell,features)
                    folder=Path(tempfile.mkdtemp(prefix=name+'-'+cell+'-',dir=root))
                    ref=run_one(bundle,model,registration,release['acceptance'],parts,parent=parent,month_reader=load,
                                output_directory=folder,output_kind='financial_static_cell_v2')
                    json_new(checkpoint,dict(descriptor=descriptor,experiment=ref))
                if cell=='A':
                    parent=reader.json(ref)|{'_reference':ref}
                refs[cell]=ref;outputs[name+'_'+cell]=ref
            folder=Path(tempfile.mkdtemp(prefix=name+'-comparison-',dir=root))
            for k,v in paired_reports(settings,reader,refs,folder).items():
                outputs[name+'_'+k]=v
            by_delay[name]=refs
        reader.confirm_unchanged()
        status.update(status='complete',training='complete',prediction='complete',evaluation='complete',portfolio='complete',
                      supervised_inputs_opened=True,outputs=outputs)
        json_new(receipt,status)
        return status

