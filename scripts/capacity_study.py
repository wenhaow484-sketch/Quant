"""运行或查看市值中性化与真实开盘竞价容量约束的 30–50 股组合研究。"""

from __future__ import annotations

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.capacity_portfolio import latest_capacity_study, run_capacity_study
from quant_core.capacity_inputs import capture_inputs
from quant_core.config import load_settings


def main() -> int:
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["status", "freeze", "run"])
    parser.add_argument("--start-month", default="2021-01")
    parser.add_argument("--end-month", default="2026-10")
    parser.add_argument("--inputs-sha", help="重放已冻结的输入清单（完整 SHA-256）")
    parser.add_argument("--initial-cash", type=float, default=100_000, help="小资金对照本金（元），同时保留百万元对照")
    parser.add_argument("--write", action="store_true", help="将只读回测结果发布写入 reports/capacity_portfolio_study_v1")
    parser.add_argument("--out", default="", help="可选：将完整 JSON 导出到指定只读路径（不写入仓库目录）")
    args = parser.parse_args()
    if (args.action == "freeze" or args.out) and not args.write:
        parser.error("写入输入快照或导出文件需要 --write")

    settings = load_settings()
    if args.action == "freeze":
        _, ref = capture_inputs(settings, args.start_month, args.end_month, persist=True)
        print(json.dumps(ref, ensure_ascii=False))
        return 0
    if args.action == "status":
        doc = latest_capacity_study(settings)
        if not doc:
            print(json.dumps({"status": "尚未发布容量研究报告"}, ensure_ascii=False, indent=2))
            return 0
        summary = {k: v for k, v in doc.items() if k != "nav_curves"}
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    report = run_capacity_study(
        settings,
        start_month=args.start_month,
        end_month=args.end_month,
        publish=args.write,
        inputs_sha=args.inputs_sha,
        initial_cash=args.initial_cash,
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {k: v for k, v in report.items() if k != "nav_curves"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
