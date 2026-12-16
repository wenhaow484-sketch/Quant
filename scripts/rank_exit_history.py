"""Run a versioned full-history daily ranking account."""
import argparse
import json

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.rank_exit_study import publish


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--keep',type=int,choices=[4,5],default=4)
    parser.add_argument('--pool',choices=['shsz','main_chinext'],default='shsz')
    parser.add_argument('--through',help='权限账户最后一个已收盘的交易日')
    parser.add_argument('--commission-bps', type=float, help='双向佣金万分之几，默认沿用工作台新账户费率；重放万三历史账本可指定 3')
    parser.add_argument('--skip-january-april',action='store_true',help='按成交日月份，1 月和 4 月不发买单；卖出和估值照常')
    args = parse_command(parser)
    print(json.dumps(publish(load_settings(),args.keep,pool=args.pool,through=args.through,
                             commission_bps=args.commission_bps,skip_january_april=args.skip_january_april),
                     ensure_ascii=False),flush=True)
