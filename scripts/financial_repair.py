"""Immutable v2 repair campaign. Each step verifies its predecessor before opening downstream data."""
import argparse
from pathlib import Path
import json
import time

import _bootstrap  # noqa: F401
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.financial_filing_subjects import read
from quant_core.financial_repair_audit import BASE,POLICY,assess_revision
from quant_core.financial_repair_frame import freeze_holdout
from quant_core.financial_exploration_audit import audit_packages
from quant_core.infra.hashing import sha256
from quant_core.infra.artifacts import file_reference
from quant_core.replay_inputs import FrozenReader


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('step',choices=['development','audit','publish','quarantine','experiment','field'])
    p.add_argument('--config')
    for q in ('security','period','field','at'):
        p.add_argument('--'+q)
    p.add_argument('--version',choices=['tested','known-holds'])
    args=parse_command(p, read_only=('field',), action='step')
    settings=load_settings(args.config);r=FrozenReader(settings);b=read(BASE)
    query=(args.security,args.period,args.field,args.at)
    if args.step=='field':
        from quant_core.financial_exploration_dataset import field_query
        from quant_core.financial_repair_experiment import RELEASE
        from quant_core.financial_repair_quarantine import KNOWN_RELEASE
        if not all(query):
            p.error('field requires --security --period --field --at (timezone required)')
        ref=read(RELEASE)['dataset'] if args.version=='tested' else r.json(read(KNOWN_RELEASE)['manifest'])['dependencies']['dataset']
        print(json.dumps(field_query(settings,r.file(ref),*query),ensure_ascii=False,default=str));return
    if any(query) or args.version:
        p.error('field selection is only valid for a field query')
    if args.step=='quarantine':
        from quant_core.financial_repair_quarantine import publish_known
        ref=file_reference(settings,publish_known(settings))
        print(json.dumps(dict(kind='financial_repair_known_holds_release_v2',manifest=ref),ensure_ascii=False));return
    if args.step=='experiment':
        from quant_core.financial_repair_experiment import run_release
        print(json.dumps(run_release(settings),ensure_ascii=False,default=str));return
    def log(name,path,started):
        print(json.dumps(dict(step=name,ref=file_reference(settings,path),seconds=round(time.monotonic()-started,2)),ensure_ascii=False),flush=True)
    t=time.monotonic()
    dev=assess_revision(settings,r.file(b['audit']),'development',frame_path=r.file(b['frame']));log('development',dev,t)
    if args.step=='development':
        return
    t=time.monotonic();frame=freeze_holdout(settings,dev);log('freeze',frame,t)
    t=time.monotonic();audit=audit_packages(settings,frame);log('holdout_sources',audit,t)
    t=time.monotonic();validation=assess_revision(settings,audit,'holdout',frame_path=frame);log('holdout_quality',validation,t)
    if args.step=='audit':
        return
    from quant_core.financial_repair_dataset import build_revision,compare
    t=time.monotonic();core,mart=build_revision(settings,[dev]);log('core',core,t);log('mart',mart,t)
    t=time.monotonic();effect=compare(settings,mart,r);log('impact',effect,t)
    from quant_core.financial_repair_validation import acceptance
    t=time.monotonic();check=acceptance(settings,dev,validation,frame,core,mart,effect);log('acceptance',check,t)
    print(json.dumps(dict(kind='financial_repair_release_v2',protocol_sha256=sha256(POLICY),baseline=b['quality'],
        **{k:file_reference(settings,v) for k,v in dict(development=dev,holdout_frame=frame,holdout_audit=audit,
            holdout=validation,core=core,dataset=mart,impact=effect,acceptance=check).items()}),ensure_ascii=False),flush=True)


if __name__=='__main__':
    main()
