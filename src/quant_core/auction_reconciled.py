"""Select reproducible daily opening auctions from independently attributed iFinD observations."""
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import pandas as pd

from .auction_preview import preview_observation
from .opening_auction import CENT, SCHEMA, number, observation


CHANNEL_RANK = {"formal":0,"basic_data_service":1,"stock_mcp_csv":2,"date_sequence":3,
                "snap_shot":4,"high_frequency":5,"stock_mcp_named":6,"stock_mcp_preview":7,
                "stock_mcp_interval_preview":8,"smart_stock_picking":9}
VALID = {"traded","no_trade"}
PUBLISHED_SCHEMA = dict(SCHEMA,amount_basis="VARCHAR",source_channel="VARCHAR",
                        confirmation_sha256="VARCHAR",screen_volume_as_reported="VARCHAR",
                        screen_amount_as_reported="VARCHAR",screen_raw_sha256="VARCHAR")


@dataclass(frozen=True, slots=True)
class Candidate:
    values: tuple
    channel: str
    digest: str
    received: str
    basis: str | None

    @property
    def valid(self):
        return self.values[4] in VALID


def priced_candidate(row, pair, channel, digest, received, *, volume_confirmed=False):
    values = observation(row,pair)
    basis = "provider_reported" if values[2] is not None else None
    if channel=="smart_stock_picking" and pair is not None:
        volume, quoted = map(number,pair)
        opening = number(row.open)
        if (volume_confirmed and volume is not None and volume>0 and volume==volume.to_integral_value()
                and opening is not None and opening>0 and opening==opening.quantize(CENT)):
            values=observation(row,(volume,volume*opening))
            basis="shares_times_unadjusted_open" if values[4]=="traded" else None
        elif volume is not None and volume>0 and volume==volume.to_integral_value() and quoted is not None and opening is not None and opening>0:
            calculated = volume*opening
            if calculated != quoted:
                # Some stock-screen numbers are rendered at lower decimal precision than the raw cash amount.
                place = max(CENT,Decimal(1).scaleb(quoted.as_tuple().exponent))
                if opening==opening.quantize(CENT) and calculated.quantize(place,rounding=ROUND_HALF_UP)==quoted:
                    values = observation(row,(volume,calculated))
                    basis = "shares_times_unadjusted_open"
                else:
                    values = (None,None,None,None,"screen_amount_unverified")
                    basis = None
    return Candidate(values,channel,digest,received,basis)


def named_candidate(row, pair, channel, digest, received):
    values = preview_observation(row,*pair)
    basis = {"traded":"shares_times_unadjusted_open","no_trade":"reported_zero"}.get(values[4])
    return Candidate(values,channel,digest,received,basis)


class DaySelection:
    def __init__(self, day, universe):
        self.day = day
        self.daily = {r.stock_code:r for r in universe.itertuples(index=False)}
        if len(self.daily)!=len(universe): raise ValueError("duplicate_daily_security")
        self.best = {}
        self.refs = {}
        self.conflicts = {}
        self.disagreements = Counter()
        self.recorded = set()
        self.screen = {}
        self.screen_digest = {}
        self.volumes = {}
        self.raw_pairs = set()

    def volume_confirmation(self, code, shares, digest):
        value = number(shares)
        if code in self.daily and value is not None and value >= 0 and value == value.to_integral_value():
            self.volumes.setdefault(code, {}).setdefault(int(value), digest)

    def source(self, ref):
        prior = self.refs.setdefault(ref["sha256"],ref)
        if prior!=ref: raise ValueError("ambiguous_auction_source")

    def put(self, code, item):
        if code not in self.daily:
            return
        old = self.best.get(code)
        if old is None:
            self.best[code]=item
            return
        if old.valid and item.valid and old.values[1:3]!=item.values[1:3]:
            labels=tuple(sorted((old.channel,item.channel)))
            self.disagreements["/".join(labels)]+=1
            # A verified exact export or existing release has precedence over a rendered display.
            exact={"formal","basic_data_service","stock_mcp_csv","date_sequence","snap_shot","high_frequency"}
            same_kind = ((old.channel in exact)==(item.channel in exact) and
                         (old.channel=="smart_stock_picking")==(item.channel=="smart_stock_picking"))
            if old.channel!="formal" and item.channel!="formal" and same_kind:
                self.conflicts.setdefault(code,set()).update((old.digest,item.digest))
        def rank(candidate):
            raw_status=candidate.values[4]
            state=0 if candidate.valid else 2 if raw_status in {"missing_value","missing_security"} else 1
            return state,CHANNEL_RANK[candidate.channel]
        if rank(item)<rank(old):
            self.best[code]=item

    def freeze_prior(self, ref, frame):
        self.source(ref)
        if set(frame.stock_code)!=self.daily.keys() or len(frame)!=len(self.daily):
            raise ValueError("existing_partition_roster_differs")
        self.prior_usable=set()
        for r in frame.itertuples(index=False):
            if r.status in VALID:
                self.prior_usable.add(r.stock_code)
            item=Candidate((r.auction_price,r.auction_volume_shares,r.auction_amount_cny,r.price_basis,r.status),
                           "formal",r.raw_sha256,r.received_at,r.amount_basis)
            if r.auction_volume_shares is not None and r.auction_amount_cny is not None:
                self.raw_pairs.add(r.stock_code)
            self.put(r.stock_code,item)
            self.recorded.add(r.stock_code)

    def frame(self, version, fallback_ref=None, fallback_at=None):
        records=[]
        for code,row in sorted(self.daily.items()):
            item=self.best.get(code)
            if item is None:
                if fallback_ref is None: raise ValueError(f"unaccounted_for_auction_member {self.day} {code}")
                item=Candidate((None,None,None,None,"missing_security"),"smart_stock_picking",
                               fallback_ref["sha256"],fallback_at,None)
            price,shares,amount,basis,status=item.values
            amount_basis=item.basis
            confirmation=None
            screened=self.screen.get(code, (None,None))
            if item.channel=="smart_stock_picking" and status in VALID:
                confirmations=self.volumes.get(code,{})
                if confirmations.keys()=={shares}:
                    confirmation=confirmations[shares]
                else:
                    status="screen_volume_conflict" if confirmations else "screen_only_unconfirmed"
            if item.digest in self.conflicts.get(code,()) and item.channel!="formal":
                status="source_conflict"
            if status not in VALID:
                price=shares=amount=basis=amount_basis=None
                if status in {"missing_value","missing_security"} and row.is_suspended and row.volume_shares==0 and row.amount_cny==0:
                    status="suspended_missing_auction"
            security=None if row.identity_warning or pd.isna(row.security_id) else str(row.security_id)
            records.append((self.day,security,code,str(price) if price is not None else None,shares,
                            str(amount) if amount is not None else None,basis,status,"iFinD",item.received,None,
                            item.digest,version,amount_basis,item.channel,confirmation,
                            str(screened[0]) if screened[0] is not None else None,
                            str(screened[1]) if screened[1] is not None else None,self.screen_digest.get(code)))
        frame=pd.DataFrame(records,columns=list(PUBLISHED_SCHEMA),dtype=object)
        frame["auction_volume_shares"]=pd.array(frame["auction_volume_shares"],dtype="Int64")
        return frame
