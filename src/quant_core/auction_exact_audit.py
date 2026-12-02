"""Verify the indexed exact auction rows against their immutable iFinD exports."""
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
from itertools import groupby
import json
from decimal import Decimal
import sqlite3

from .ifind_mcp_auction_rows import export_rows
from .lake import utc_now
from .market_factor_store import update_pointer, write_object
from .published_experiments import PublicationReader


def source_db(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)
    db.execute("pragma query_only=on")
    return db


def row_checksum(code, shares, amount, digest):
    data = json.dumps([code, shares, amount, digest], ensure_ascii=True, separators=(",", ":"))
    return int.from_bytes(sha256(data.encode("ascii")).digest(), "big")


def verify_exports(settings, root, start, through):
    reader = PublicationReader(settings)
    checksums = defaultdict(int)
    counts = Counter()
    sources = {}
    with closing(source_db(settings.state / "ifind_mcp_auction_stage.sqlite")) as db:
        db.execute("begin")
        cursor = db.execute("""select src,day,code,v,a from bars where day between ? and ?
                               order by src,day,code""", (start, through))
        source_info = {sid: (dict(path=path,sha256=digest), at) for sid,path,digest,at in
                       db.execute("select id,path,sha,received from sources")}
        for sid, rows in groupby(cursor, key=lambda r:r[0]):
            ref, received = source_info[sid]
            raw = reader.json(ref)
            if ref["path"].startswith("raw/ifind_mcp_csv/"):
                parent = reader.json(raw["parent"])
                values = export_rows(parent, raw)
            elif ref["path"].startswith("raw/ifind_mcp/"):
                parent = raw
                values = export_rows(parent)
            else:
                raise ValueError("unknown_exact_export_source")
            data = {(d,c):(v,a) for c,d,v,a in values if start<=d<=through}
            if parent["received_at"] != received:
                raise ValueError("exact_export_receipt_time_mismatch")
            for _,day,code,v,a in rows:
                expected = data.get((day,code))
                if expected is None or tuple(None if x is None else Decimal(x) for x in (v,a)) != tuple(
                        None if x is None else Decimal(x) for x in expected):
                    raise ValueError(f"exact_export_index_mismatch {day} {code}")
                checksums[day] ^= row_checksum(code,v,a,ref["sha256"])
                counts[day] += 1
            sources[str(sid)] = dict(ref=ref,received_at=received)
    report = dict(start=start,through=through,source_count=len(sources),rows=sum(counts.values()),
                  sources=sources,days={d:[n,hex(checksums[d])] for d,n in sorted(counts.items())})
    result = write_object(settings,root/"exact_index_audits",report)
    update_pointer(root/"exact_index_latest.json",dict(ref=result,checked=utc_now()))
    return report
