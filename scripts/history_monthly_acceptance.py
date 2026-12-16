"""Run the plan-bound consumer alongside the monthly price downloader."""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.early_monthly_acceptance import KIND, run_once
from quant_core.locking import exclusive_file_lock
from quant_core.market_factor_follow import environment


def follow(settings):
    root = settings.reports/KIND
    cli = [sys.executable,'-X','utf8','-u','-B',str(Path(__file__).resolve()),'once','--write']
    with exclusive_file_lock(root/'worker.lock'):
        while True:
            # Every published checkpoint is a restart boundary. Load the current
            # verifier and release its memory before reading the next month.
            path = root/'status.json'
            previous = path.read_bytes() if path.is_file() else None
            result = subprocess.run(cli,env=environment(settings),check=False)
            if (result.returncode not in (0,2) or not path.is_file()
                    or (result.returncode == 2 and path.read_bytes() == previous)):
                time.sleep(60)
                continue
            state = json.loads(path.read_bytes())
            if state['state']=='complete':
                return state
            active = state['state']=='progress' or (state['state']=='retry' and 'job' in state)
            time.sleep(1 if active else 60)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['once','follow','status'])
    args = parse_command(parser, read_only=('status',))
    settings = load_settings()
    if args.action=='status':
        path = settings.reports/KIND/'status.json'
        state = json.loads(path.read_bytes()) if path.is_file() else dict(state='not_started')
    elif args.action=='follow':
        state = follow(settings)
    else:
        state = run_once(settings)
    display = state if args.action=='status' else {k:state[k] for k in ('state','at','job','evidence') if k in state}
    print(json.dumps(display,ensure_ascii=False),flush=True)
    raise SystemExit(2 if state['state']=='retry' else 0)
