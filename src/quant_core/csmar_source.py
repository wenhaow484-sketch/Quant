"""Offline CSMAR exports. Keep byte locators even for rejected logical CSV records."""
import csv
import hashlib
import io
import re
import zipfile
from pathlib import Path, PurePosixPath

from .lake import sha256


ANN = 'AEC_FinResAnn'
DETAIL = 'AEC_FinErrCrrct'
COMMON = ('Stkcd', 'ShortName', 'Accper', 'Typrep', 'IfCorrect', 'DeclareDate')
HEADERS = {
    ANN: 'Symbol DeclareDate Accper RestatementReason RestatementType CorrectionType ShortName '
         'AnnouncementID Title DirectorDecisionDate CorrectionDescription CrrctDisclosureSubject '
         'CorrectionInitiator ISExposed ISRegPenalties ISLagging ISAffectIncomeTaxRate '
         'ISAffectIncomeTax CmltvAdjustAccount SurplusChange ISAccountingFirmAudit AccountingFirmName',
    DETAIL: 'Symbol DeclareDate CorrectionDescription CorrectionYear CorrectionAccouPeri ReportObject '
            'StateTypeCode ShortName AnnouncementID Title MisrepDisclosureDate ISLagging ReportType ChgNum '
            'AccountingSubjectCode AccountingSubject SubjectType AmmoutBefore AdjustmentAmount AmmoutAfter '
            'AccountPolicyChgName',
}
FIELDS = {
    'total_assets': ('FS_Combas', '1', 'A001000000', ('资产总计',)),
    'total_liabilities': ('FS_Combas', '1', 'A002000000', ('负债合计',)),
    'total_equity': ('FS_Combas', '1', 'A003000000', ('所有者权益合计',)),
    'liabilities_and_equity': ('FS_Combas', '1', 'A004000000', ('负债和所有者权益总计', '负债及所有者权益总计')),
    'net_profit': ('FS_Comins', '2', 'B002000000', ('净利润',)),
    'operating_cashflow': ('FS_Comscfd', '3', 'C001000000', ('经营活动产生的现金流量净额',)),
}
MAIN = ('FS_Combas', 'FS_Comins', 'FS_Comscfd')
LOCATORS = ('src_start', 'src_end', 'src_line', 'src_last_line', 'src_parse')
TEXT_QUOTES = {ANN: {'Title', 'CorrectionDescription', 'CorrectionInitiator', 'CrrctDisclosureSubject',
                     'AccountingFirmName'}, DETAIL: {'Title', 'AccountPolicyChgName','AccountingSubject'}}
RECORD_START = re.compile(rb'^"?[0-9]{6}"?,')


def evidence(path):
    return dict(path=str(path.resolve()), name=path.name, bytes=path.stat().st_size, sha256=sha256(path))


def table_name(name):
    return PurePosixPath(name).stem.split('[')[0]


def inventory(folder, docs):
    folder, docs = Path(folder).resolve(strict=True), Path(docs).resolve(strict=True)
    inputs, manuals = [], []
    for p in sorted(folder.rglob('*')):
        if not p.is_file():
            continue
        if not p.resolve().is_relative_to(folder):
            raise ValueError('input link outside specified import directory')
        info = evidence(p)
        members = []
        if p.suffix.lower() == '.zip':
            with zipfile.ZipFile(p) as archive:
                names = set()
                for entry in archive.infolist():
                    if entry.is_dir():
                        continue
                    name = entry.filename
                    parts = PurePosixPath(name)
                    if (parts.is_absolute() or '..' in parts.parts or '\\' in name or ':' in name
                            or name.casefold() in names):
                        raise ValueError('ambiguous or unsafe ZIP member')
                    names.add(name.casefold())
                    with archive.open(entry) as f:
                        digest = hashlib.file_digest(f, 'sha256').hexdigest()
                    members.append(dict(name=name, sha256=digest, bytes=entry.file_size))
        elif p.suffix.lower() in ('.csv', '.txt'):
            members.append({k: info[k] for k in ('name', 'sha256', 'bytes')})
        inputs.append(dict(**info, members=members))
    for p in sorted(docs.iterdir()):
        if p.is_file() and p.suffix.lower() in ('.pdf', '.xlsx', '.txt'):
            if not p.resolve().is_relative_to(docs):
                raise ValueError('reference outside specified documentation directory')
            manuals.append(evidence(p))
    return dict(inputs=inputs, references=manuals)


def encoding(path):
    with path.open('rb') as f:
        start = f.read(4)
    if start.startswith(b'\xef\xbb\xbf'):
        return 'utf-8-sig'
    # Check the entire stream: ASCII column names alone cannot identify GB18030.
    for codec in ('utf-8', 'gb18030'):
        try:
            with path.open(encoding=codec, newline='') as f:
                while f.read(1024 * 1024):
                    pass
            return codec
        except UnicodeDecodeError:
            continue
    raise ValueError('unrecognized export encoding')


def parse_one(data, codec, header, table):
    text = data.decode(codec).removesuffix('\n').removesuffix('\r')
    try:
        rows = list(csv.reader(io.StringIO(text, newline=''), strict=True))
        if len(rows) == 1 and len(rows[0]) == len(header):
            return rows[0], 'standard'
        return None, 'wrong_column_or_record_count'
    except csv.Error:
        pass
    # The observed export quotes every cell. A bare quote is recoverable only
    # inside a named prose field with all N-1 quoted delimiters still intact.
    if table in TEXT_QUOTES and text.startswith('"') and text.endswith('"'):
        parts = text[1:-1].split('","')
        if len(parts) == len(header):
            bare = {col for col, value in zip(header, parts) if '"' in value.replace('""', '')}
            cells = dict(zip(header, parts))
            aligned = (re.fullmatch(r'\d{6}', cells['Symbol'])
                       and re.fullmatch(r'\d{4}-\d{2}-\d{2}', cells['DeclareDate'])
                       and re.fullmatch(r'\d*',cells['AnnouncementID']))
            if bare and bare <= TEXT_QUOTES[table] and aligned:
                return [s.replace('""', '"') for s in parts], 'recovered_text_quote'
    return None, 'invalid_quoting'


def csv_records(path, table, codec):
    """Yield the header, then exhaustive byte intervals [start,end) in the archived CSV."""
    with path.open('rb') as f:
        first = f.readline()
        header = next(csv.reader([first.decode(codec)], strict=True))
        if (not header or len(set(h.casefold() for h in header)) != len(header)
                or any(not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', h) or h.lower().startswith('src_')
                       for h in header)):
            raise ValueError('invalid or duplicate CSV column name')
        required = HEADERS.get(table, '').split() or (COMMON if table in MAIN else ())
        if set(required) - set(header):
            raise ValueError(f'missing source columns for {table}: {sorted(set(required) - set(header))}')
        yield header
        line, offset = 1, len(first)
        start, line_start = offset, line + 1
        data = b''
        codec = 'utf-8' if codec == 'utf-8-sig' else codec
        for piece in f:
            if data and RECORD_START.match(piece) and parse_one(data+piece,codec,header,table)[1]!='standard':
                yield (start, offset, line_start, line, 'unclosed_record'), None
                data = b''
            if not data:
                start, line_start = offset, line + 1
            data += piece
            line += 1
            offset += len(piece)
            row, state = parse_one(data, codec, header, table)
            if row is not None or state == 'wrong_column_or_record_count':
                yield (start, offset, line_start, line, state), row
                data = b''
        if data:
            yield (start, offset, line_start, line, 'unclosed_record'), None


def des_fields(path):
    text = path.read_text(encoding=encoding(path))
    return re.findall(r'^\s*([A-Za-z][A-Za-z0-9_]*)\s*\[', text, re.MULTILINE)
