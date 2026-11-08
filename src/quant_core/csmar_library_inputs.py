"""Keep unusable exports in the source ledger without preventing intake of independent tables."""
import hashlib
from pathlib import Path, PurePosixPath
import zipfile

from .csmar_financial import archive_file, archive_inputs
from .csmar_source import evidence
from .market_month import file_reference


def scan(folder,docs):
    root=Path(folder).resolve(strict=True)
    manuals=Path(docs).resolve(strict=True)
    inputs=[]
    for path in sorted(root.rglob('*')):
        if not path.is_file():
            continue
        if not path.resolve().is_relative_to(root):
            raise ValueError('link outside the requested input batch')
        item=evidence(path)
        members=[]
        if path.suffix.lower()=='.zip':
            try:
                with zipfile.ZipFile(path) as archive:
                    seen=set()
                    for entry in archive.infolist():
                        if entry.is_dir():
                            continue
                        name=entry.filename
                        posix=PurePosixPath(name)
                        if (posix.is_absolute() or '..' in posix.parts or '\\' in name or ':' in name
                                or name.casefold() in seen or entry.flag_bits & 1):
                            raise ValueError('unsafe, ambiguous or encrypted member')
                        seen.add(name.casefold())
                        with archive.open(entry) as stream:
                            digest=hashlib.file_digest(stream,'sha256').hexdigest()
                        members.append(dict(name=name,bytes=entry.file_size,sha256=digest))
            except (zipfile.BadZipFile,ValueError,NotImplementedError) as exc:
                members=[]
                item['source_issue']=type(exc).__name__+': invalid or unreadable archive'
        elif path.suffix.lower() in ('.csv','.txt'):
            members.append({k:item[k] for k in ('name','bytes','sha256')})
        inputs.append(dict(**item,members=members))
    refs=[]
    for path in sorted(manuals.iterdir()):
        if path.is_file() and path.suffix.lower() in ('.pdf','.xlsx','.txt'):
            if not path.resolve().is_relative_to(manuals):
                raise ValueError('link outside requested reference directory')
            refs.append(evidence(path))
    return dict(inputs=inputs,references=refs)


def register(settings,group,archived):
    """Record every name but store identical content once, including an archive renamed by a user."""
    known={r['sha256']:r for r in archived.values()}
    for item in group['references']+group['inputs']:
        objects=[item,*item.get('members',[])]
        if all(o['sha256'] in known for o in objects):
            for o in objects:
                archived[o['sha256']+'/'+Path(o['name']).name]=known[o['sha256']]
            continue
        if item.get('source_issue'):
            with Path(item['path']).open('rb') as f:
                path=archive_file(f,settings.raw/'csmar',item)
            raw={item['sha256']+'/'+item['name']:file_reference(settings,path)}
        else:
            raw,_,_=archive_inputs(settings,dict(references=[],inputs=[item|{'members':item.get('members',[])}]))
        archived.update(raw)
        known.update({r['sha256']:r for r in raw.values()})
