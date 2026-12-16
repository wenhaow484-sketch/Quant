"""Publish and inspect versioned sector financial inputs using the configured warehouse."""
import argparse
from datetime import date
import json
from pathlib import Path
import sys

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from quant_core.infra.cli import parse_command
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.csmar_financial import archive_file, read
from quant_core.csmar_library_store import verify_wide
from quant_core.csmar_indicator_library import local_stamp, rows
from quant_core.csmar_indicator_pit import Unavailable
from quant_core.csmar_sector_release import build, open_panel, open_release
from quant_core.csmar_sector_statements import COLUMNS, PROTOCOL, SectorHistory, scope_for, visible_main
from quant_core.infra.hashing import sha256
from quant_core.locking import exclusive_file_lock
from quant_core.replay_inputs import FrozenReader


def filing_archive(settings, folder=None):
    policy=read(PROTOCOL)
    expected={v['pdf_sha256'] for v in policy['revenue_controls'].values()}
    expected.update(v['sha256'] for v in policy['ttm_control']['sources'])
    root=settings.raw/'official_filings'/'csmar_sector_v1'
    if folder is not None:
        with exclusive_file_lock(settings.state/'csmar-sector-official-filings.lock'):
            for p in sorted(folder.glob('*.pdf')):
                h=sha256(p)
                if h in expected:
                    with p.open('rb') as stream:
                        archive_file(stream,root,dict(name='filing.pdf',sha256=h,bytes=p.stat().st_size))
    for h in expected:
        if sha256(root/h/'filing.pdf')!=h:
            raise ValueError('registered original PDF digest mismatch')
    return len(expected)


def field(settings, security, period, term, at):
    stamp = local_stamp(at)
    with SectorHistory(settings) as book:
        issuer = book.lib.issuer(security)
        if stamp.date() > book.lib.through:
            raise Unavailable('beyond_exported_correction_window')
        if not issuer.seen.date() <= stamp.date() <= issuer.last.date():
            raise Unavailable('outside_frozen_identity_observation_span')
        symbol = book.lib.identities(security)[0][0][:6]
        kind = scope_for(book.kinds.get((symbol,period),set()))
        if kind == 'ambiguous':
            raise Unavailable('ambiguous_sector_template')
        if kind != 'unknown':
            if term not in book.policy['terms']:
                raise Unavailable('term_not_mapped_for_sector_template')
            return book.term(issuer,symbol,kind,term,period,stamp)
        if term not in book.lib.policy['terms']:
            raise Unavailable('term_not_mapped_for_general_statement')
        return book.revision_term(issuer,term,period,stamp)


def features(settings, security, at):
    stamp = local_stamp(at)
    with SectorHistory(settings) as book:
        issuer = book.lib.issuer(security)
        p = visible_main(issuer,stamp,book.policy)
        symbol = book.lib.identities(security)[0][0][:6]
        kind = scope_for(book.kinds.get((symbol,p),set()))
        if kind not in book.policy['templates']:
            raise Unavailable('no_unique_specialist_template_for_latest_report')
        return [book.formula(issuer,symbol,kind,s,p,stamp)
                for s in book.lib.specs.values() if s['role']=='primary']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest='command',required=True)
    for key in ('archive-filings','build','check','coverage','panel','field','features'):
        cmd = cmds.add_parser(key)
        if key=='archive-filings':
            cmd.add_argument('--source-dir',required=True,type=Path)
        if key in ('field','features','panel'):
            cmd.add_argument('--security',required=True)
        if key in ('field','features'):
            cmd.add_argument('--at',required=True,help='timestamp with timezone')
        if key=='field':
            cmd.add_argument('--term',required=True)
            cmd.add_argument('--period',required=True,type=date.fromisoformat)
        if key=='panel':
            cmd.add_argument('--date',required=True,type=date.fromisoformat)
        if key=='coverage':
            cmd.add_argument('--pool',choices=['all','price_valid'],default='all')
            cmd.add_argument('--group',choices=['full','template','stage','year','month','april'],default='full')
            cmd.add_argument('--segment')
            cmd.add_argument('--metric',choices=[*COLUMNS,'any','all'],default='all')
    a=parse_command(parser, read_only=('check', 'coverage', 'panel', 'field', 'features'), action='command')
    settings=load_settings()
    try:
        if a.command=='archive-filings':
            result=dict(verified_pdfs=filing_archive(settings,a.source_dir))
        elif a.command=='build':
            result=build(settings)
        elif a.command=='field':
            result=field(settings,a.security,a.period,a.term,a.at)
        elif a.command=='features':
            result=features(settings,a.security,a.at)
        elif a.command=='panel':
            with open_panel(settings) as con:
                result=rows(con,'SELECT * FROM sector_panel WHERE security_id=? AND trade_date::DATE=?',
                            [a.security,a.date])
        else:
            manifest,months,outputs=open_release(settings)
            if a.command=='coverage':
                with duckdb.connect() as con:
                    result=rows(con,'SELECT * FROM read_parquet(?) WHERE pool=? AND "group"=? AND metric=? '
                                'AND (? IS NULL OR segment=?) ORDER BY segment',
                                [str(outputs['coverage']),a.pool,a.group,a.metric,a.segment,a.segment])
            else:
                reader=FrozenReader(settings)
                catalog=reader.json(manifest['dependencies']['catalog'])
                wide=reader.json(catalog['dependencies']['wide'])
                verify_wide(settings,wide)
                parent=read(PROJECT_ROOT/read(PROTOCOL)['parent'])
                old_months=reader.json(parent['parent_panel'])['months']
                for ref in old_months.values():
                    reader.file(reader.json(ref)['outputs']['panel'])
                result=dict(verified_outputs=list(outputs),months_250=len(months),months_200=len(old_months),
                            native_tables=len(wide['parts']),official_pdfs=filing_archive(settings),
                            status=wide['status'],dependencies=manifest['dependencies'])
    except Unavailable as exc:
        result=dict(value=None,status=str(exc))
    print(json.dumps(result,ensure_ascii=False,default=str,allow_nan=False))


if __name__=='__main__':
    main()
