"""Observe every admitted single factor after admission without changing its status or horizon."""

import _bootstrap
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.mining_followthrough import observe


if __name__ == '__main__':
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument('--write', action='store_true', required=True)
    parser.parse_args()
    observe(load_settings())
