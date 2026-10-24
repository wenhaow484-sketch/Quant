"""原 csv_to_parquet：默认只读预览；--write 仅允许创建新的未验证文件。"""

import argparse
import json
from pathlib import Path
import _bootstrap  # noqa: F401
from quant_core.config import load_settings, within_root
from quant_core.market import read_qmt_csv
from quant_core.quality import profile_daily
from quant_core.storage import write_parquet_new


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--input", help="数据根目录内的相对 CSV 路径；默认旧 QMT 单股样本")
    parser.add_argument("--output", default="600000_SH_2025.parquet", help="未验证 QMT Parquet 目录内相对文件名")
    parser.add_argument("--adjustment", choices=["unknown", "none", "front", "back"], default="unknown")
    parser.add_argument("--volume-unit", choices=["unknown", "shares", "lots"], default="unknown")
    parser.add_argument("--write", action="store_true", help="显式创建新文件；不覆盖任何已有文件")
    args = parser.parse_args()
    settings = load_settings(args.config)
    source = within_root(settings.data_root, args.input) if args.input else settings.qmt_sample
    destination = within_root(settings.quarantine_daily, args.output)
    frame = read_qmt_csv(source, adjustment=args.adjustment, volume_unit=args.volume_unit)
    frame["source_file"] = source.relative_to(settings.data_root).as_posix()
    print(json.dumps({"mode": "write_new" if args.write else "dry_run", "source": str(source), "destination": str(destination), "quality": profile_daily(frame)}, ensure_ascii=False, indent=2))
    if args.write:
        print("新文件已创建:", write_parquet_new(frame, destination))
    else:
        print("预览完成；未写文件。结构检查通过仍不代表行情可信。")


if __name__ == "__main__":
    main()
