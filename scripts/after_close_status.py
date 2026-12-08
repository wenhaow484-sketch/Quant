"""只读核对最近交易日四类盘后数据，以及历史分钟补库能否放行。"""
import json

import _bootstrap
from quant_core.after_close_priority import history_admission
from quant_core.config import load_settings


if __name__ == "__main__":
    result = history_admission(load_settings())
    print(json.dumps(result, ensure_ascii=True), flush=True)
    raise SystemExit(0 if result["ready"] else 2)
