"""Check historical sector, size and concentration against the registered account ledgers."""
import json
import _bootstrap
from quant_core.config import load_settings
from quant_core.selection_exposure import build_exposures

if __name__=='__main__':
    print(json.dumps(build_exposures(load_settings()),ensure_ascii=False),flush=True)
