"""Run the local 196 issuer-year annual-report review or verify its frozen release."""
import argparse
import json

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.annual_recovery_queue import RELEASE, publish_queue
from quant_core.annual_recovery_verify import publish_verify
from quant_core.config import load_settings
from quant_core.ml_complete_queue import read
from quant_core.infra.publication import PublicationReader


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('queue','build','verify','export'))
    args=parse_command(parser)
    settings=load_settings()
    if args.action=='export':
        from quant_core.legacy_campaigns.annual_recovery_report import export
        print(export(settings))
        raise SystemExit(0)
    if args.action=='queue':
        refs={'queue':publish_queue(settings)}
    elif args.action=='build':
        from quant_core.annual_recovery_companions import publish_companions
        from quant_core.annual_recovery_profit import publish_profit
        from quant_core.annual_recovery_projection import publish_projection
        refs={'queue':publish_queue(settings)}
        refs['profit']=publish_profit(settings,refs['queue'])
        refs['companions']=publish_companions(settings,refs['queue'])
        refs['panel']=publish_projection(settings,refs['queue'],refs['profit'],refs['companions'])
        refs['quality']=publish_verify(settings,refs)
    else:
        refs=read(RELEASE)
        reader=PublicationReader(settings)
        for key in ('queue','profit','companions','quality','panel'):
            manifest=reader.json(refs[key])
            for ref in manifest['outputs'].values():
                reader.file(ref)
        if publish_verify(settings,refs)!=refs['quality']:
            raise ValueError('Published quality checks differ from the current implementation')
    print(json.dumps(refs,indent=2,ensure_ascii=False))
