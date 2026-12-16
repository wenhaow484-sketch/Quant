"""只读核对盘后严格验收和独立的历史分钟传输条件。"""
import json

import _bootstrap
from quant_core.after_close_priority import history_admission, minute_transfer_admission
from quant_core.config import load_settings


if __name__ == "__main__":
    settings = load_settings()
    result = history_admission(settings)
    result["minute_transfer"] = minute_transfer_admission(settings)
    print(json.dumps(result, ensure_ascii=True), flush=True)
    raise SystemExit(0 if result["ready"] else 2)
