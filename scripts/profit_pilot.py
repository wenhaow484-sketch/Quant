"""Build or verify the independent V9 historical profit supplement."""
import argparse
import json

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.profit_pilot import NAME, RELEASE, V9, publish_filing_review, publish_panel, read
from quant_core.profit_pilot_structured import publish_structured
from quant_core.profit_pilot_cases import publish_cases
from quant_core.profit_pilot_diagnosis import publish_diagnosis
from quant_core.legacy_campaigns.profit_pilot_verify import export_public, verify
from quant_core.infra.publication import PublicationReader


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('build','verify','export'))
    args = parse_command(parser, read_only=('verify',))
    settings = load_settings()
    if args.action=='build':
        structured = publish_structured(settings, read(V9), settings.reports / NAME)
        printed = publish_filing_review(settings)
        ref = publish_panel(settings, structured, printed)
        summary, _ = verify(settings, ref)
        cases = publish_cases(settings,ref)
        gaps = publish_diagnosis(settings,read(V9),structured,settings.reports / NAME)
        print(json.dumps({'verified_panel':ref,'months':summary['months'],'cases':cases,'evidence_gaps':gaps},
                         ensure_ascii=False))
    else:
        release = read(RELEASE)
        reader = PublicationReader(settings)
        panel = reader.json(release['panel'])
        for name in ('filings','structured','cases','evidence_gaps'):
            stage = reader.json(release[name])
            for reference in stage['outputs'].values():
                reader.file(reference)
            if name in ('filings','structured') and release[name]!=panel['dependencies'][name]:
                raise ValueError('Mismatched evidence dependency: '+name)
            if name=='cases' and stage['dependencies']['panel']!=release['panel']:
                raise ValueError('Case review refers to a different panel')
            if name=='evidence_gaps' and stage['dependencies']['structured']!=release['structured']:
                raise ValueError('Gap review refers to a different structured publication')
        summary, monthly = verify(settings, release['panel'])
        if args.action=='export':
            export_public(summary, monthly)
        print(json.dumps(summary['coverage'],ensure_ascii=False))
