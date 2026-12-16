"""复核冻结的 17 项普通分钟大额差异。plan、verify 只读，run 需要冻结计划和 --write。"""

import json

import _bootstrap  # noqa: F401
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.minute_large_gaps import run, verify


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "verify"))
    parser.add_argument("--config")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--plan-sha256")
    parser.add_argument("--receipt-sha256")
    a = parser.parse_args(argv)
    if (
        (a.command == "run") != a.write
        or a.write != (a.plan_sha256 is not None)
        or (a.command == "verify") != (a.receipt_sha256 is not None)
    ):
        parser.error("仅 run 需要 --write 和 --plan-sha256，仅 verify 需要 --receipt-sha256")
    settings = load_settings(a.config)
    report = (
        verify(settings, a.receipt_sha256)
        if a.command == "verify"
        else run(settings, write=a.write, plan_sha256=a.plan_sha256)
    )
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    return 2 if report["status"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
