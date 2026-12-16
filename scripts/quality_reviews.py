"""查看或另存历史复核结果。不发出网络请求，不改变原研究版本。"""

import json

import _bootstrap
from quant_core import quality_reviews
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("domain", choices=quality_reviews.DOMAINS)
    parser.add_argument("--through")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    if bool(args.through) != args.write:
        parser.error("发布请同时提供 --through YYYY-MM-DD 和 --write，查看现有结果请省略二者")
    settings = load_settings()
    result = (quality_reviews.publish(settings, args.domain, args.through) if args.write
              else quality_reviews.status(settings, args.domain))
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
