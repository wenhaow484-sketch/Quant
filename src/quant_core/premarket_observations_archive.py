"""Replay the original observation ranks from their frozen inputs before inspecting any outcomes."""

from datetime import date, datetime, time
from functools import lru_cache

import pandas as pd

from . import closing_selection as selection
from . import closing_update, data_api, premarket_clock
from .infra.hashing import fingerprint
from .infra.publication import PublicationReader
from .market_formula import INTERPRETER_SHA256, compile_formula
from .request_control import BILLING_TIMEZONE
from .stock_pools import MAIN, pool_ranks

# This study is one fixed release, never a search for the most recent/best cohort.
COHORT = "7c308cd897f18d048a5379a6b5c99d24ee01f1268016c9066fa3a5ad5520798d"
ARCHIVE = dict(path=f"reports/{selection.KIND}/{MAIN}/releases/{COHORT}.json", sha256=COHORT)
EXPRESSION = "-log(rolling_mean(amount_cny,20))"
FIELDS = [*selection.SIGNAL_COLUMNS, "open", "close", "pre_close", "limit_up", "limit_down", "in_trade_list"]
STATUS_TIMES = ["trade_observed_at", "st_observed_at", "suspension_observed_at"]
TIMES = [*STATUS_TIMES, "plain_received_at"]
TOP_FIELDS = ["rank", "stock_code", "security_id", "score", "mean_amount_cny"]


def _require(ok, message):
    if not ok:
        raise ValueError("observation_" + message)


def validate_ranks(signal, saved, replay):
    _require(
        len(saved) == signal["rows"] == len(replay)
        and signal["ranked"] == int(saved["rank"].notna().sum()) >= 10,
        "rank_counts",
    )
    _require(
        not any(saved[k].isna().any() or saved[k].duplicated().any() for k in ["security_id", "stock_code"]),
        "identities",
    )
    _require(set(saved.columns) == set(replay.columns), "rank_fields")
    for name in replay.columns:
        a, b = saved[name].reset_index(drop=True), replay[name].reset_index(drop=True)
        _require(((a.isna() & b.isna()) | a.eq(b).fillna(False)).all(), "rank_mismatch_" + name)
    _require(signal["top"] == replay.iloc[:10][TOP_FIELDS].to_dict("records"), "top_mismatch")


def check_window(sessions, day, signal):
    _require(sessions == sorted(set(sessions)) and day in sessions, "calendar")
    pos = sessions.index(day)
    _require(
        pos >= 19
        and pos + 1 < len(sessions)
        and signal["next_session"] == sessions[pos + 1]
        and signal["sources"]["window"] == sessions[pos - 19 : pos + 1],
        "session_window",
    )


def seal(day, item, full, now):
    target = item["next_session"]
    parent = premarket_clock.local(full["sealed_at"])
    recorded = premarket_clock.local(item["sealed_at"])
    first = datetime.combine(date.fromisoformat(day), time(15, 1), BILLING_TIMEZONE)
    _require(first <= parent <= recorded <= premarket_clock.local(now), "seal_chronology")
    deadline = premarket_clock.cutoff(target)
    return dict(
        sealed_at=recorded.isoformat(),
        full_sealed_at=parent.isoformat(),
        cutoff=deadline.isoformat(),
        timely=recorded < deadline,
    )


def _one_day(data, day):
    _require(
        not data.empty
        and data.trade_date.eq(pd.Timestamp(day)).all()
        and data.stock_code.notna().all()
        and data.stock_code.is_unique,
        "day_rows",
    )
    return data.sort_values("stock_code", ignore_index=True)


class OriginalInputs:
    """Bounded caches share overlapping trailing windows, not future observations."""

    def __init__(self, settings):
        self.reader = PublicationReader(settings)
        self.settings = settings
        self.calendar = {}
        self.daily = lru_cache(maxsize=36)(self._daily)
        self.ids = lru_cache(maxsize=2)(self._ids)
        self.formula = compile_formula(EXPRESSION)

    def _daily(self, day, path, sha256):
        data = data_api.read_pinned_parquet(
            self.reader.file(dict(path=path, sha256=sha256)), columns=FIELDS + TIMES
        )
        return _one_day(data, day)

    def quotes(self, day, ref):
        return self.daily(day, ref["path"], ref["sha256"])

    def _ids(self, path, sha256):
        data = data_api.read_pinned_parquet(
            self.reader.file(dict(path=path, sha256=sha256)),
            columns=["trade_date", "stock_code", "security_id", "identity_warning"],
        )
        ids = data.loc[data.trade_date.eq(data.trade_date.max()) & data.identity_warning.eq(False)]
        _require(
            not ids.empty and ids.stock_code.is_unique and ids.security_id.notna().all(), "identity_anchor"
        )
        return ids.set_index("stock_code").security_id

    def sessions(self, ref):
        key = fingerprint(ref)
        if key not in self.calendar:
            self.reader.calendar(ref)
            dates, used = closing_update._calendar(self.settings, ref, 2026, False)
            _require(used == ref, "calendar_version")
            self.calendar[key] = [d.date().isoformat() for d in dates]
        return self.calendar[key]

    def replay(self, src, sealed_at):
        anchor = src["identity_anchor"]
        ids = self.ids(anchor["path"], anchor["sha256"])
        parts, frames = src["partitions"], []
        for day in src["window"]:
            if day in parts:
                data = self.quotes(day, parts[day])
                for field in TIMES:
                    observed = data[field].dropna().unique()
                    _require(
                        len(observed) > 0 and all(premarket_clock.local(v) <= sealed_at for v in observed),
                        "quote_after_seal_" + field,
                    )
                f = data[selection.SIGNAL_COLUMNS].copy()
                f["security_id"] = f.stock_code.map(ids).fillna(f.stock_code)
                f["post_chain"] = None
            else:
                month = data_api.read_pinned_parquet(
                    self.reader.file(parts[day[:7]]),
                    columns=selection.SIGNAL_COLUMNS + ["security_id", "post_chain"],
                )
                f = _one_day(month.loc[month.trade_date.eq(pd.Timestamp(day))], day)
            frames.append(f)
        return selection.rank_close(self.formula, pd.concat(frames, ignore_index=True), src["window"])

    def check(self, day, ref, now):
        item = self.reader.json(ref)
        src = item["sources"]
        full = self.reader.json(src["full_signal"])
        _require(
            item["pool"] == src["pool"] == MAIN
            and src["pool_contract"] == "shsz_ordinary_except_star_v1"
            and full["signal_date"] == item["signal_date"] == day
            and full["next_session"] == item["next_session"]
            and full["sources"]
            == {k: v for k, v in src.items() if k not in ("pool", "pool_contract", "full_signal")},
            "scope",
        )
        check_window(self.sessions(src["calendar"]), day, item)
        stamps = seal(day, item, full, now)
        contract = src["contract"]
        admission = self.reader.json(contract["admission"])
        _require(
            contract["factor"] == selection.FACTOR
            and selection.FACTOR in admission["admitted"]
            and contract["expression"] == admission["factors"][selection.FACTOR]["expression"] == EXPRESSION
            and contract["interpreter"] == INTERPRETER_SHA256,
            "factor",
        )
        replay = self.replay(src, premarket_clock.local(full["sealed_at"]))
        scoped = pool_ranks(replay, MAIN)
        for signal, expected in [(full, replay), (item, scoped)]:
            validate_ranks(signal, data_api.read_pinned_parquet(self.reader.file(signal["data"])), expected)
        previous = src["partitions"][day]
        bars = self.quotes(day, previous).set_index("stock_code")
        ranked = scoped.loc[scoped["rank"].notna()]
        subset = bars.loc[ranked.stock_code]
        for field, value in dict(
            entry_candidate=True,
            in_trade_list=True,
            units_verified=True,
            is_st=False,
            is_suspended=False,
            identity_warning=False,
            trade_status_native="0",
        ).items():
            _require(subset[field].eq(value).fillna(False).all(), "prior_" + field)
        for field in TIMES:
            _require(subset[field].notna().all(), "missing_prior_" + field)
        return dict(
            day=day,
            target=item["next_session"],
            **stamps,
            signal=ref,
            original_timing=item["timing"],
            full_signal=src["full_signal"],
            full_data=full["data"],
            all_candidates=item["data"],
            rows=item["rows"],
            ranked=item["ranked"],
            calendar=src["calendar"],
            producer=contract["producer"],
            original_quotes=previous,
            top=[r | dict(previous_close=str(bars.at[r["stock_code"], "close"])) for r in item["top"]],
        )

    def cohort(self, now):
        archive = self.reader.json(ARCHIVE)
        days = sorted(archive["days"])
        _require(
            archive["kind"] == selection.KIND
            and archive["pool"] == MAIN
            and len(days) == 14
            and days[0] == "2026-11-26"
            and days[-1] == archive["as_of"] == "2026-12-15",
            "cohort",
        )
        rows = [self.check(d, archive["days"][d]["signal"], now) for d in days]
        _require([r["target"] for r in rows] == days[1:] + ["2026-12-16"], "cohort_gap")
        return rows
