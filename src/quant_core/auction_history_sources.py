"""Offline replay of the receipts in a completed opening-auction collection."""
from collections import defaultdict
from contextlib import ExitStack, closing
from datetime import datetime
from functools import lru_cache
import json
from pathlib import Path

from .auction_exact_audit import row_checksum, source_db
from .auction_preview import CODE, check_calibration, preview_rows, scoped_preview_rows
from .auction_reconciled import Candidate, named_candidate, priced_candidate
from .identity_alias import ALIAS, EFFECTIVE, OLD
from .ifind_auction_job import cached_batches
from .opening_auction import FIELDS, KIND, number, unpack
from .published_experiments import PublicationReader


def load_pointer(path):
    return json.loads(path.read_bytes())


def raw_pair(selection, code, pair, channel, ref, received):
    if code not in selection.daily:
        return
    if pair is not None and all(number(v) is not None for v in pair):
        selection.raw_pairs.add(code)
    verified = False
    if channel=="smart_stock_picking" and pair is not None:
        volume=number(pair[0])
        verified=volume is not None and selection.volumes.get(code,{}).keys()=={volume}
    selection.put(code, priced_candidate(selection.daily[code], pair, channel, ref["sha256"], received,
                                         volume_confirmed=verified))


def rendered_pair(selection, code, pair, channel, ref, received):
    if code not in selection.daily:
        return
    if all(v is not None for v in pair):
        selection.raw_pairs.add(code)
    selection.put(code, named_candidate(selection.daily[code], pair, channel, ref["sha256"], received))


def screen_rows(raw, day):
    label = "%s年%s月%s日" % tuple(day.split("-"))
    if (raw["provider"] != "ifind_data_api" or raw["endpoint"] != "smart_stock_picking"
            or label not in raw["query"]["searchstring"] or raw["response"]["errorcode"] != 0):
        raise ValueError("wrong_stock_screen_scope")
    stamp = day.replace("-", "")
    tables = raw["response"].get("tables") or []
    if not tables:
        return {}
    table, = tables
    cols = table["table"]
    codes, vols, amounts = (cols[k] for k in ("股票代码", f"竞价量[{stamp}]", f"竞价金额[{stamp}]"))
    if len(set(codes)) != len(codes) or not len(codes) == len(vols) == len(amounts):
        raise ValueError("invalid_screen_columns")
    return dict(zip(codes, zip(vols, amounts)))


class HistorySources(ExitStack):
    def __init__(self, settings, archive, independent, exact_ref):
        super().__init__()
        self.settings = settings
        self.reader = PublicationReader(settings)
        self.exact = self.reader.json(exact_ref)
        self.calibration = load_pointer(archive / "precision_audit.json")
        check_calibration(self.reader, self.calibration)
        def db(path):
            return self.enter_context(closing(source_db(path)))
        self.exact_db = db(settings.state / "ifind_mcp_auction_stage.sqlite")
        self.named_db = db(settings.state / "ifind_mcp_auction_capture.sqlite")
        self.last_db = db(settings.state / "ifind_mcp_auction_named_20261130.sqlite")
        self.preview_db = db(settings.state / "ifind_mcp_auction_preview.sqlite")
        self.screen_db = db(independent / "screen" / "index.sqlite")
        self.independent_db = db(independent / "capture.sqlite")
        self.inline = defaultdict(lambda: defaultdict(set))
        for day, code, path in load_pointer(archive / "batch_inline_existing_raw.json")["keys"]:
            self.inline[day][path].add(code)
        self.controls = defaultdict(list)
        for folder in ("screen_probe","screen_alternates"):
            for pointer in sorted((independent / folder).glob("*.json")):
                ref = load_pointer(pointer).get("ref")
                if ref:
                    self.controls[pointer.stem[-10:]].append(ref)
        self.year_ref = load_pointer(independent / "year_without_csv.json")["reference"]
        raw = self.reader.json(self.year_ref)
        if raw["endpoint"] != "date_sequence" or raw["response"]["errorcode"] != 0:
            raise ValueError("invalid_historical_sequence")
        self.year_at = raw["received_at"]
        self.year_rows = defaultdict(list)
        for entry in raw["response"]["tables"]:
            for stamp,v,a in zip(entry["time"],*(entry["table"][f] for f in FIELDS),strict=True):
                self.year_rows[stamp[:10]].append((entry["thscode"],(v,a)))

    def exact_values(self, selection):
        day = selection.day
        n, checksum = 0, 0
        for code,v,a,sid in self.exact_db.execute("select code,v,a,src from bars where day=?", (day,)):
            source = self.exact["sources"][str(sid)]
            ref = source["ref"]
            checksum ^= row_checksum(code,v,a,ref["sha256"])
            n += 1
            selection.source(ref)
            raw_pair(selection,code,(v,a),"stock_mcp_csv",ref,source["received_at"])
        if [n,hex(checksum)] != self.exact["days"].get(day,[0,"0x0"]):
            raise ValueError(f"exact_export_changed_after_audit {day}")
        refs, _ = cached_batches(self.settings,self.reader,day,selection.daily)
        for ref in refs:
            raw = self.reader.json(ref)
            selection.source(ref)
            codes = raw["query"]["codes"].split(",")
            pairs = unpack(raw["result"],codes)
            for code in codes:
                raw_pair(selection,code,pairs.get(code),"basic_data_service",ref,raw["received_at"])

    def screens(self, selection):
        day = selection.day
        refs = [dict(path=p,sha256=h) for p,h in self.screen_db.execute(
            "select path,sha from days where day=? order by cohort desc", (day,))]
        primary = {r["sha256"] for r in refs}
        refs.extend(r for r in self.controls[day] if r["sha256"] not in primary)
        fallback = None
        for ref in refs:
            raw = self.reader.json(ref)
            try:
                rows = screen_rows(raw,day)
            except KeyError:
                if ref["sha256"] in primary:
                    raise
                continue  # alternate field probe; not the two dated auction fields
            selection.source(ref)
            if fallback is None:
                fallback = ref,raw["received_at"]
            for code,pair in rows.items():
                if code in selection.daily:
                    if code not in selection.screen or None not in pair:
                        selection.screen[code] = pair
                        selection.screen_digest[code] = ref["sha256"]
                    raw_pair(selection,code,pair,"smart_stock_picking",ref,raw["received_at"])
        return fallback

    def named(self, selection, db, channel):
        if channel == "stock_mcp_named":
            sql = "select c.code,p.path,p.sha,c.returned_code from captured c join packets p using(sha) where c.day=?"
        else:
            sql = "select o.code,r.path,r.sha,o.code from observations o join receipts r using(sha) where o.day=?"
        groups = defaultdict(list)
        for code,path,digest,actual in db.execute(sql,(selection.day,)):
            groups[path,digest].append((code,actual))
        for (path,digest),members in groups.items():
            ref = dict(path=path,sha256=digest)
            raw = self.reader.json(ref)
            if (raw["requested_day"] != selection.day or raw["provider"] != "ifind_stock_mcp"
                    or raw["endpoint"] != "get_stock_performance"):
                raise ValueError("wrong_named_receipt")
            expected = set(CODE.findall(raw["query"]))
            if not {c for c,_ in members}.issubset(expected):
                raise ValueError("indexed_stock_outside_request")
            rows = scoped_preview_rows(raw,selection.day,expected,selection.daily)
            selection.source(ref)
            for code,actual in members:
                if (code==OLD and actual==ALIAS and code not in rows and selection.day<EFFECTIVE
                        and ALIAS not in selection.daily):
                    alt=preview_rows(raw).get((ALIAS,selection.day))
                    if alt is not None and all(x is not None for x in alt):
                        selection.raw_pairs.add(code)
                        selection.put(code,Candidate((None,None,None,None,"historical_code_auction_unconfirmed"),
                                      channel,digest,raw["received_at"],None))
                        continue
                rendered_pair(selection,code,rows.get(code,(None,None)),channel,ref,raw["received_at"])

    @lru_cache(maxsize=48)
    def interval(self, path):
        ref = dict(path=path,sha256=Path(path).stem)
        raw = self.reader.json(ref)
        if raw["provider"] != "ifind_stock_mcp" or raw["endpoint"] != "get_stock_performance":
            raise ValueError("wrong_interval_auction_receipt")
        return ref,raw["received_at"],set(CODE.findall(raw["query"])),preview_rows(raw)

    def controls_for_day(self, selection):
        day = selection.day
        if self.year_rows[day]:
            selection.source(self.year_ref)
            for code,pair in self.year_rows[day]:
                raw_pair(selection,code,pair,"date_sequence",self.year_ref,self.year_at)
        for path,codes in self.inline[day].items():
            ref,received,requested,rows = self.interval(path)
            selection.source(ref)
            if not codes.issubset(requested):
                raise ValueError("interval_selection_outside_request")
            for code in codes:
                rendered_pair(selection,code,rows[code,day],"stock_mcp_interval_preview",ref,received)

    def independent(self, selection):
        day = selection.day
        rows = self.independent_db.execute("""select r.channel,r.path,r.sha,t.code,t.stamp from returned t
                join receipts r on r.id=t.receipt and r.day=t.day and r.channel=t.channel where t.day=?""",(day,))
        groups = defaultdict(dict)
        for channel,path,digest,code,stamp in rows:
            groups[channel,path,digest][code]=stamp
        for (channel,path,digest),selected in groups.items():
            ref = dict(path=path,sha256=digest)
            raw = self.reader.json(ref)
            if raw["provider"] != "ifind_data_api" or raw["endpoint"]!=channel or raw["response"]["errorcode"]!=0:
                raise ValueError("wrong_independent_channel")
            if not selected.keys() <= set(raw["query"]["codes"].split(",")):
                raise ValueError("independent_key_outside_request")
            selection.source(ref)
            found=set()
            for item in raw["response"].get("tables") or []:
                code=item["thscode"]
                if code not in selected or code not in selection.daily:
                    continue
                times=item["time"]
                stamp=selected[code]
                t=datetime.fromisoformat(stamp)
                if stamp!=max(times) or t.date().isoformat()!=day or code in found:
                    raise ValueError("unexpected_independent_auction_timestamp")
                found.add(code)
                i=times.index(stamp)
                values=item["table"]
                if channel=="snap_shot":
                    if (t.hour,t.minute)!=(9,29):
                        raise ValueError("snapshot_after_continuous_session_start")
                    raw_pair(selection,code,(values["volume"][i],values["amount"][i]),channel,ref,raw["received_at"])
                else:
                    if channel=="high_frequency" and t.strftime("%H:%M:%S")=="09:30:00":
                        volume=values["volume"][i]
                    elif channel=="date_sequence" and t.strftime("%H:%M:%S")=="00:00:00":
                        volume=values[FIELDS[0]][i]
                    else:
                        raise ValueError("wrong_volume_confirmation_time")
                    selection.volume_confirmation(code,volume,digest)
            if found != selected.keys() & selection.daily.keys():
                raise ValueError("missing_indexed_independent_member")

    def fill(self, selection):
        self.exact_values(selection)
        self.independent(selection)
        self.named(selection,self.preview_db,"stock_mcp_preview")
        db = self.last_db if selection.day=="2026-11-30" else self.named_db
        self.named(selection,db,"stock_mcp_named")
        self.controls_for_day(selection)
        return self.screens(selection)
