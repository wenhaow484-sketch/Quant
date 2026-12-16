"""Publish a new, reconciled security attribution from the pinned historical accounts."""
import argparse
import json
import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.security_attribution import publish
from quant_core.security_attribution_verify import verify

if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['publish','verify'],default='publish',nargs='?')
    args=parse_command(parser, read_only=('verify',))
    print(json.dumps((verify if args.action=='verify' else publish)(load_settings()),indent=2))
