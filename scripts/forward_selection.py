"""Capture and verify dated inputs for the five-factor comparison."""
import argparse
import json

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.forward_finance_inputs import receive_due
from quant_core.forward_finance_quality import review_inputs
from quant_core.forward_selection_campaign import run_due, status, verify_scorers
from quant_core.forward_shadow import account_status, process_shadow
from quant_core.forward_shadow_release import certify


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['receive','review','recheck','run-due','status','verify-scorers',
                                           'account-due','account-status','certify-execution'])
    args = parse_command(parser, read_only=('status', 'verify-scorers', 'account-status'))
    settings = load_settings()
    actions={'status':status,'verify-scorers':verify_scorers,'run-due':run_due,
             'account-due':process_shadow,'account-status':account_status,'certify-execution':certify}
    if args.action in actions:
        result=actions[args.action](settings)
    else:
        receipts=receive_due(settings)
        result=([review_inputs(settings,ref,refresh_caps=args.action=='review') for ref in receipts]
                if args.action!='receive' else receipts)
    print(json.dumps(result, ensure_ascii=False, indent=2))
