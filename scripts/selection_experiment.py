"""Register, run and compare the pre-specified control accounts in the research lab."""
import argparse
import json
from uuid import uuid4

import duckdb
import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.lab_runner import run_job
from quant_core.lab_spec import resolved
from quant_core.lab_store import LabStore
from quant_core.infra.artifacts import immutable_report
from quant_core.infra.publication import PublicationReader
from quant_core.selection_experiment import paired_net_returns, registered_specs, verify_prefix, verify_release


def execute(store,study,spec):
    with store.connection() as c:
        ids=[r[0] for r in c.execute('SELECT run_id FROM lab_memberships WHERE study_id=? ORDER BY rowid',(study,))]
    for key in ids:
        row=store.get(key)
        if resolved(row['spec'])==resolved(spec) and row['state']=='complete':
            return key,store.result(key)['results'][0]
    key,_=store.register(spec,uuid4().hex,study=study)
    print(spec['name'],key,flush=True)
    run_job(store.settings,key)
    return key,store.result(key)['results'][0]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('window',choices=['pilot','historical','verify'])
    parser.add_argument('--study',help='复用已登记的同池对照实验组')
    args=parse_command(parser, read_only=('verify',), action='window')
    settings=load_settings()
    if args.window=='verify':
        print(json.dumps(verify_release(settings),ensure_ascii=False,indent=2))
        return
    store=LabStore(settings)
    plan,specs=registered_specs(args.window)
    study=args.study or store.new_study(plan['study'],'example')
    print('study',study,flush=True)
    reader=PublicationReader(settings)
    with duckdb.connect() as con:
        def read(ref):
            return con.read_parquet(str(reader.file(ref))).df()
        navs,results,prefixes,refs={},{},{},{}
        for algo,spec in specs.items():
            key,item=execute(store,study,spec)
            refs[algo]=store.get(key)['published']
            account=item['account']
            navs[algo]=read(account['outputs']['nav'])
            navs[algo].attrs['initial_cash']=account['contract']['initial_cash']
            metrics=read(account['outputs']['phase_metrics'])
            rank=read(account['outputs']['ranking'])
            attribution=read(account['benchmark']['attribution']).sort_values('date').groupby('phase').tail(1)
            results[algo]=dict(run=key,net_median=float(metrics.total_return.median()),
                rank_ic=float(rank.rank_ic.mean()),rank_days=int(rank.rank_ic.count()),
                mean_stock_weight_median=float(metrics.mean_invested_weight.median()),
                fees_slippage_median=float(metrics.costs.median()),
                dates=len(rank),phases=len(metrics),holding_mean=float(attribution.holding_contribution.mean()),
                cash_mean=float(attribution.cash_contribution.mean()),cost_mean=float(attribution.cost_contribution.mean()))
            if args.window=='pilot':
                replay=spec | dict(mode='replay',source=f'local/{key}/0',stop=plan['prefix_stop'],name=spec['name']+' · 短窗口')
                short,part=execute(store,study,replay)
                prefixes[algo]=dict(run=short,rows=verify_prefix(part['account'],account,read))
        if args.window=='pilot':
            old=specs['XGBoost'] | dict(mode='replay',source=f"local/{results['XGBoost']['run']}/0",
                incomplete_cycle_policy='do_not_start',name='原完整周期 · 现金归因核验')
            key,item=execute(store,study,old)
            cash=read(item['account']['benchmark']['attribution']).query('phase==19')
            if len(cash)!=60 or not cash.net_nav.eq(1).all() or not cash.holding_contribution.eq(0).all():
                raise ValueError('原完整周期现金账户不符')
            prefixes['full_cash']=dict(run=key,days=len(cash),holding_contribution=0.,
                                       cash_contribution=float(cash.cash_contribution.iloc[-1]))
        report=dict(study=study,window=args.window,plan=plan,specs=specs,sources=refs,results=results,
                    prefix_checks=prefixes,paired=paired_net_returns(navs,plan),research_ready=False)
        target=immutable_report(settings,'selection_increment_'+args.window,report)
        print('report',target,flush=True)


if __name__=='__main__':
    main()
