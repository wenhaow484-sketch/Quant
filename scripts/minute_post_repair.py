"""只读核对 2024-06-26 后复权失败批。--write 仅补取缺少的原批，写独立候选，不变更正式分区。"""

import json
import sys

import _bootstrap  # noqa: F401
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.locking import LockHeldError
from quant_core.minute_review_api import repair
from quant_core.provider import ProviderError


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--local-only", action="store_true", help="仅复核已有原始回执，缺失也不联网")
    args = parser.parse_args(argv)
    try:
        result = repair(load_settings(args.config), write=args.write, local_only=args.local_only)
    except LockHeldError:
        result = dict(phase="writer_busy")
    except ProviderError as exc:
        result = dict(phase="interrupted", category=exc.category)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("post_repair_") else None
        result = dict(phase="needs_review", error_type=type(exc).__name__, reason=reason)
    print(json.dumps(result, allow_nan=False))
    return 0 if result["phase"] in {"missing_receipt", "receipt_checked", "candidate_verified"} else 2


if __name__ == "__main__":
    sys.exit(main())
