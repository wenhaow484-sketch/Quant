"""Run a validated local experiment or a previously submitted UI job."""
import argparse
import json
from pathlib import Path
from uuid import uuid4

import _bootstrap
from quant_core.config import load_settings
from quant_core.lab_runner import run_job
from quant_core.lab_store import LabStore


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    commands=parser.add_subparsers(dest='action',required=True)
    commands.add_parser('worker').add_argument('id')
    commands.add_parser('run').add_argument('spec',type=Path)
    args=parser.parse_args()
    settings=load_settings()
    if args.action=='run':
        spec=json.loads(args.spec.read_text(encoding='utf-8-sig'))
        key,_=LabStore(settings).register(spec,uuid4().hex)
        print(key,flush=True)
    else:
        key=args.id
    run_job(settings,key)


if __name__=='__main__':
    main()
