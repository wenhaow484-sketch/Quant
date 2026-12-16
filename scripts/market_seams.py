"""Verify missing adjusted-price edges for adjacent months of a published market dataset."""
import argparse
import json

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.market_seams import collect
from quant_core.infra.publication import PublicationReader


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--market-sha',help='immutable historical market-factor release (default: current)')
    parser.add_argument('--left',help='verify a single edge starting at this YYYY-MM')
    args = parse_command(parser)
    settings = load_settings()
    receipt = collect(settings,args.market_sha,args.left)
    body = PublicationReader(settings).json(receipt)
    print(json.dumps(receipt),flush=True)
    if len(body['outcomes'])!=len(body['requested']) or any(i['state']=='blocked' for i in body['outcomes'].values()):
        raise SystemExit(2)
