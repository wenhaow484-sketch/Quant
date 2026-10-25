"""默认仅打印固定计划；--write 才允许采集。HTTP 每次均须另给显式参数。"""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from quant_core.config import load_settings
from quant_core.interface_probe import probe_plan, run_probe


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config')
    parser.add_argument('--write', action='store_true')
    parser.add_argument('--allow-http-this-run', action='store_true')
    args = parser.parse_args()
    if not args.write:
        print(json.dumps({'dry_run': True, 'requests': probe_plan()}, ensure_ascii=False, indent=2))
        return
    result = run_probe(load_settings(args.config), allow_http=args.allow_http_this_run)
    print(json.dumps({'run_id': result['run_id'], 'overall': result['overall'],
                      'downloaded': result['downloaded'], 'reused': result['reused'],
                      'calls': result['calls']}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
