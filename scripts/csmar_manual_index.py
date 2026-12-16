"""Extract field locations and printed type/unit from local licensed manuals (offline pypdf)."""
import argparse
import hashlib
import json
import re
from pathlib import Path

import _bootstrap  # noqa: F401
from quant_core.infra.cli import parse_command

# Read only explicit schema rows in the layout. A blank unit remains unknown.
ROW = re.compile(r'^\s*\d+\s+([A-Za-z][A-Za-z0-9_]*)\s+.+?\s+([NCDTI])\s+(\d+)(?:\s+(\d+))?(?:\s+(.+?))?\s*$')
UNITS = {'元','千元','万元','亿元','股','元/股','元／股','%','天','次','倍','万元/人'}


def build(docs):
    from pypdf import PdfReader
    out = {}
    for path in sorted(Path(docs).glob('*.pdf')):
        with path.open('rb') as source:
            digest=hashlib.file_digest(source,'sha256').hexdigest()
        fields={}
        for i,page in enumerate(PdfReader(str(path)).pages,1):
            for line in (page.extract_text(extraction_mode='layout') or '').splitlines():
                match=ROW.match(line)
                if match:
                    code,kind,width,scale,rest=match.groups()
                    word=(rest or '').split()[:1]
                    fields.setdefault(code,[]).append(dict(page=i,type=kind,width=int(width),
                              scale=int(scale) if scale else None,unit=word[0] if word and word[0] in UNITS else None))
        out[digest]=dict(name=path.name,fields=fields)
    return out


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--docs',required=True,type=Path)
    parser.add_argument('--output',required=True,type=Path)
    args = parse_command(parser)
    result=build(args.docs)
    with args.output.open('x',encoding='utf-8') as out:
        json.dump(result,out,ensure_ascii=False,sort_keys=True)
