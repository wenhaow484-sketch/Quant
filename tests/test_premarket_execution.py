"""独立合成报价。完全不读取行情、个人账户或网络。"""

import json
import unittest
from dataclasses import replace
from decimal import Decimal as D

from quant_core.premarket_execution import (
    Account,
    Auction,
    Intent,
    Position,
    State,
    Terms,
    freeze,
    settle,
)

PRIOR, DAY, NEXT = "2026-12-01", "2026-12-02", "2026-12-03"
FIRST, SECOND = "600001.SH", "300001.SZ"
STAMP = DAY + "T09:14:59+08:00"
FEES = Terms(".0003", 5, ".0005", ".00001", ".001", ".01")
FREE = Terms(0, 0, 0, 0, 0, ".01")
BUY = Intent(FIRST, "buy", 300, "10.20")
SELL = Intent(FIRST, "sell", 300, "9.80")
STATE = State(DAY, PRIOR + "T20:00:00+08:00", False, False, 11, 9, 10, 1000, verified=True, action_clear=True)
PRINT = Auction(DAY, 10, 100000, 10, False, False, 11, 9, 10, verified=True, action_clear=True)


def start(cash=10000, **kwargs):
    return Account.start(cash, PRIOR, **kwargs)


def holding(cash=7000, shares=300, code=FIRST, **kwargs):
    return Account(PRIOR, cash, cash + 10 * shares, 0, (Position(code, shares, 10, PRIOR),), **kwargs)


def plan(account=None, intents=(BUY,), state=STATE, terms=FEES, stamp=STAMP):
    return freeze(account or start(), DAY, stamp, intents, {i.code: state for i in intents}, terms)


def matched(frozen, bar=PRINT):
    return settle(frozen, {FIRST: bar})


class FreezeTests(unittest.TestCase):
    def test_future_state_does_not_change_order_reason_or_hash(self):
        late = replace(STATE, available_at=DAY + "T09:16:00+08:00")
        future = replace(late, is_st=True, suspended=True, reference="10.01", security_id="changed")
        self.assertEqual(plan(state=late), plan(state=future))
        self.assertEqual(plan(state=future).states, ((FIRST, None),))

    def test_duplicate_identity_cannot_reserve_twice(self):
        one = replace(STATE, security_id="same")
        with self.assertRaisesRegex(ValueError, "duplicate security identity"):
            plan(intents=(BUY, replace(BUY, code=SECOND)), state=one)

    def test_strict_shanghai_cutoff_and_aware_timestamps(self):
        self.assertEqual(plan(stamp=DAY + "T01:14:59Z"), plan())
        self.assertIsNone(plan(stamp=PRIOR + "T21:00:00+08:00").reason)
        for at in [DAY + "T09:15+08:00", DAY + "T01:25Z", DAY + "T09:30+08:00"]:
            batch = plan(stamp=at)
            self.assertEqual(batch.reason, "missed_cutoff")
            self.assertEqual(matched(batch).fills[0].shares, 0)
        for at in [DAY + "T09:00:00", PRIOR + "T06:59:59Z"]:
            with self.assertRaises(ValueError):
                plan(stamp=at)
        with self.assertRaises(ValueError):
            plan(Account.start(1000, DAY))

    def test_missing_unverified_late_and_unknown_status_cannot_open(self):
        for record, expected in (
            (None, "missing_state"),
            (replace(STATE, day=NEXT), "state_day_mismatch"),
            (replace(STATE, available_at=None), "state_not_available"),
            (replace(STATE, available_at=DAY + "T09:14:59.1+08:00"), "state_not_available"),
            (replace(STATE, verified=False), "unverified_state"),
            (replace(STATE, suspended=None), "unknown_status"),
            (replace(STATE, suspended=True), "suspended"),
            (replace(STATE, is_st=True), "st"),
            (replace(STATE, is_st=None), "unknown_status"),
            (replace(STATE, reference=None), "unknown_reference"),
            (replace(STATE, limit_up=None), "unknown_limit"),
            (replace(STATE, max_buy_shares=None), "missing_or_insufficient_prior_capacity"),
            (replace(STATE, action_clear=None), "unresolved_corporate_action"),
        ):
            with self.subTest(expected=expected):
                fill = matched(plan(state=record)).fills[0]
                self.assertEqual(fill.reason, expected)
                self.assertEqual((fill.order.shares, fill.shares, fill.costs.total), (0, 0, 0))

    def test_scope_blocks_star_bj_and_funds_without_blocking_old_exit(self):
        for code in [FIRST, "000001.SZ", "002001.SZ", SECOND, "301001.SZ"]:
            self.assertEqual(plan(intents=(replace(BUY, code=code),)).orders[0].shares, 300)
        for code in ["688001.SH", "920001.BJ", "510001.SH", "900001.SH", "200001.SZ"]:
            self.assertEqual(plan(intents=(replace(BUY, code=code),)).orders[0].reason, "outside_universe")
        star = "688001.SH"
        frozen = plan(holding(code=star), (replace(SELL, code=star),), replace(STATE, is_st=True))
        self.assertEqual(settle(frozen, {star: replace(PRINT, is_st=True)}).account.positions, ())

    def test_sequential_reserves_and_causal_lot_capacity(self):
        batch = plan(start(3100), (BUY, replace(BUY, code=SECOND)), replace(STATE, max_buy_shares=290))
        self.assertEqual([o.shares for o in batch.orders], [200, 100])
        self.assertEqual([o.reserved for o in batch.orders], [D("2047.06"), D("1026.03")])
        self.assertEqual(plan(start("1026.02")).orders[0].reason, "insufficient_cash")
        self.assertEqual(plan(intents=(replace(BUY, shares=101),)).orders[0].reason, "invalid_buy_lot")
        self.assertEqual(plan(intents=(replace(BUY, limit_price=12),)).orders[0].reason, "limit_outside_band")

    def test_no_sales_or_free_slots_can_fund_same_open(self):
        for initial, expected in [
            (holding(cash=0), "insufficient_cash"),
            (holding(max_positions=1), "no_slot"),
        ]:
            batch = plan(initial, (SELL, replace(BUY, code=SECOND)))
            result = settle(batch, {FIRST: PRINT, SECOND: PRINT})
            self.assertEqual(result.fills[0].shares, 300)
            self.assertEqual(result.fills[1].reason, expected)
            self.assertFalse(result.account.positions)
        missing = plan(holding(), (replace(BUY, code=SECOND),))
        self.assertEqual(missing.orders[0].reason, "unknown_portfolio_status")

    def test_never_promote_later_ranks_after_rejection_or_partial_fill(self):
        batch = plan(start(max_positions=1), (BUY, replace(BUY, code=SECOND)))
        self.assertEqual(batch.orders[1].reason, "no_slot")
        for vol, qty in [(0, 0), (10000, 100), (9999999, 300)]:
            report = settle(batch, {FIRST: replace(PRINT, volume_shares=vol), SECOND: PRINT})
            self.assertEqual([f.shares for f in report.fills], [qty, 0])
            self.assertEqual(report.plan.orders, batch.orders)

    def test_t_plus_one_oversell_and_old_inventory_only(self):
        self.assertEqual(plan(intents=(SELL,)).orders[0].reason, "insufficient_holdings")
        self.assertEqual(plan(holding(shares=200), (SELL,)).orders[0].reason, "insufficient_holdings")
        with self.assertRaises(ValueError):
            plan(intents=(BUY, SELL))
        bought = matched(plan()).account
        with self.assertRaises(ValueError):
            plan(bought, (SELL,))
        nxt = freeze(
            bought,
            NEXT,
            DAY + "T21:00+08:00",
            (SELL,),
            {FIRST: replace(STATE, day=NEXT, available_at=DAY + "T20:00+08:00")},
            FEES,
        )
        sold = matched(nxt, replace(PRINT, day=NEXT))
        self.assertEqual(sold.fills[0].shares, 300)
        self.assertEqual(sold.account.cash, D("9982.44"))

    def test_prospective_requires_evidence_and_still_is_only_simulation(self):
        before = start(mode="prospective")
        self.assertEqual(plan(before).reason, "missing_registration")
        state = replace(STATE, security_id="id1", evidence="state-proof")
        unverified = freeze(before, DAY, STAMP, [BUY], {FIRST: state}, FEES, registration="registered-v1")
        self.assertEqual(matched(unverified).fills[0].reason, "missing_fees_evidence")
        fees = replace(FEES, evidence="commission-receipt")
        frozen = freeze(before, DAY, STAMP, [BUY], {FIRST: state}, fees, registration="registered-v1")
        self.assertEqual(matched(frozen).fills[0].reason, "missing_auction_evidence")
        result = matched(frozen, replace(PRINT, security_id="id1", evidence="auction-proof"))
        self.assertEqual(result.fills[0].shares, 300)
        self.assertEqual(result.account.mode, "prospective")
        self.assertTrue(result.simulated)
        self.assertFalse(result.actual_fills_verified or result.research_ready)


    def test_prospective_sell_needs_sellable_balance(self):
        pos = Position(FIRST, 300, 10, PRIOR, security_id="id1")
        acct = Account(PRIOR, 7000, 10000, 0, (pos,), mode="prospective")
        state = replace(STATE, security_id="id1", evidence="state-proof")
        terms = replace(FEES, evidence="broker-terms")
        quote = replace(PRINT, security_id="id1", evidence="auction-proof")
        for available, shares in [(None, 0), (0, 0), (100, 100), (300, 300)]:
            snapshot = replace(state, sellable_shares=available)
            frozen = freeze(acct, DAY, STAMP, [SELL], {FIRST: snapshot}, terms, registration="registered-v1")
            fill = matched(frozen, quote).fills[0]
            self.assertEqual(fill.shares, shares)
            if available is None:
                self.assertEqual(fill.reason, "missing_sellable_shares")

    def test_action_clearance_is_never_implicit(self):
        state = State(DAY, STAMP, False, False, 11, 9, 10, 300, verified=True)
        quote = Auction(DAY, 10, 10000, 10, False, False, 11, 9, 10, verified=True)
        for result in (matched(plan(state=state)), matched(plan(), quote)):
            self.assertEqual(result.fills[0].reason, "unresolved_corporate_action")
            self.assertEqual(result.fills[0].shares, 0)


class SettlementTests(unittest.TestCase):
    def test_preopen_action_conflict_survives_a_normal_looking_quote(self):
        for pre in [replace(STATE, action_clear=None), replace(STATE, reference="9.99")]:
            frozen = plan(holding(), (SELL,), pre)
            report = matched(frozen, replace(PRINT, close=11))
            position = report.account.positions[0]
            self.assertTrue(position.quarantined)
            self.assertEqual((position.mark, position.pending_exit), (10, 300))
            self.assertEqual(report.account.stress_equity, 7000)
            with self.assertRaises(ValueError):
                replace(report, research_ready=True)

    def test_odd_lot_only_when_exiting_remaining_inventory(self):
        full = plan(holding(shares=230), (replace(SELL, shares=230),))
        self.assertEqual(matched(full).fills[0].shares, 230)
        partial = matched(full, replace(PRINT, volume_shares=22000))
        self.assertEqual((partial.fills[0].shares, partial.account.positions[0].pending_exit), (200, 30))
        odd = plan(holding(shares=230), (replace(SELL, shares=130),))
        self.assertEqual(odd.orders[0].reason, "odd_lot_not_full_exit")

    def test_rejected_exit_stays_on_book_and_does_not_allow_topping_up(self):
        blocked = matched(plan(holding(), (SELL,)), replace(PRINT, price=9)).account
        fresh = replace(STATE, day=NEXT, available_at=DAY + "T20:00+08:00")
        batch = freeze(blocked, NEXT, NEXT + "T08:00+08:00", [BUY], {FIRST: fresh}, FEES)
        self.assertEqual(batch.orders[0].reason, "pending_exit")
        result = matched(batch, replace(PRINT, day=NEXT))
        self.assertEqual(result.account.positions[0].pending_exit, 300)
        self.assertEqual(result.account.cash, 7000)

    def test_two_sided_reconciliation_across_partial_fills_and_positions(self):
        before = holding()
        frozen = plan(before, (SELL, replace(BUY, code=SECOND)))
        result = settle(
            frozen,
            {
                FIRST: replace(PRINT, price="10.10", close="10.25", volume_shares=10000),
                SECOND: replace(PRINT, price="9.90", close="9.85", volume_shares=20000),
            },
        )
        self.assertEqual([f.shares for f in result.fills], [100, 200])
        costs = sum(f.costs.total for f in result.fills)
        self.assertEqual(result.account.cash, D(7000 + 1010 - 1980) - costs)
        self.assertEqual(result.account.equity, D(10000 + 10 + 50 - 10) - costs)
        self.assertEqual(result.account.peak, result.account.equity)

    def test_post_cutoff_valuation_never_sells(self):
        late = plan(holding(), (SELL,), stamp=DAY + "T09:15+08:00")
        result = matched(late, replace(PRINT, close="9.50"))
        self.assertEqual(result.fills[0].reason, "missed_cutoff")
        self.assertEqual(result.account.equity, 9850)
        self.assertEqual(result.account.positions[0].pending_exit, 300)

    def test_auction_failures_are_not_interchangeable(self):
        batch = plan()
        for quote, reason in (
            (None, "missing_auction"),
            (replace(PRINT, day=NEXT), "auction_day_mismatch"),
            (replace(PRINT, verified=False), "unverified_auction"),
            (replace(PRINT, volume_shares=None), "missing_auction_volume"),
            (replace(PRINT, volume_shares=0), "no_auction_trade"),
            (replace(PRINT, volume_shares=9999), "auction_capacity_below_lot"),
            (replace(PRINT, price=None), "invalid_auction_price"),
            (replace(PRINT, price=11), "limit_up"),
            (replace(PRINT, price="10.20"), "limit_not_crossed"),
            (replace(PRINT, price="10.19"), "slippage_exceeds_limit"),
            (replace(PRINT, limit_up="10.50"), "price_band_changed"),
            (replace(PRINT, suspended=True), "suspended"),
            (replace(PRINT, is_st=True), "st"),
            (replace(PRINT, security_id="other"), "identity_changed"),
            (replace(PRINT, reference="9.99"), "reference_changed"),
            (replace(PRINT, action_clear=False), "unresolved_corporate_action"),
        ):
            with self.subTest(reason=reason):
                report = matched(batch, quote)
                fill = report.fills[0]
                self.assertEqual((fill.status, fill.reason, fill.shares), ("rejected", reason, 0))
                self.assertEqual((report.account.cash, report.account.equity), (10000, 10000))

    def test_known_opening_volume_and_costs_per_parent_order(self):
        report = matched(plan(), replace(PRINT, volume_shares=29999, close="10.30"))
        fill = report.fills[0]
        self.assertEqual((fill.status, fill.shares, fill.gross), ("partial", 200, 2000))
        self.assertEqual((fill.costs.commission, fill.costs.transfer), (5, D(".02")))
        self.assertEqual((fill.costs.stamp, fill.costs.slippage), (0, 2))
        self.assertEqual((report.account.cash, report.account.equity), (D("7992.98"), D("10052.98")))
        self.assertEqual(report.account.peak, D("10052.98"))
        sold = matched(plan(holding(), (SELL,)), replace(PRINT, price="10.01"))
        sale = sold.fills[0]
        self.assertEqual((sale.gross, sale.costs.commission, sale.costs.stamp), (3003, 5, D("1.50")))
        self.assertEqual((sale.costs.transfer, sale.costs.slippage), (D(".03"), 3))
        self.assertEqual(sold.account.cash, D("9993.47"))

    def test_round_cents_before_summing_and_ad_valorem_commission(self):
        terms = Terms(".001", 0, ".0005", ".000005", ".000005", ".01")
        sold = matched(plan(holding(), (replace(SELL, shares=100),), terms=terms))
        costs = sold.fills[0].costs
        self.assertEqual(
            (costs.commission, costs.stamp, costs.transfer, costs.slippage), (1, D(".50"), D(".01"), D(".01"))
        )
        self.assertEqual(sold.account.equity, D("9998.48"))

    def test_stress_terms_are_independent_of_base_cash_and_positions(self):
        raw = replace(PRINT, volume_shares=30000)
        base, stress = matched(plan(), raw), matched(plan(terms=FEES.stressed()), raw)
        self.assertEqual([base.fills[0].shares, stress.fills[0].shares], [300, 100])
        self.assertEqual([base.fills[0].costs.slippage, stress.fills[0].costs.slippage], [3, 2])
        self.assertEqual(base.account.equity, D("9991.97"))
        self.assertEqual(stress.account.equity, D("9992.99"))
        self.assertNotEqual(base.account.chain, stress.account.chain)

    def test_price_volume_and_close_never_change_order_or_prior_state(self):
        before = start()
        states = {FIRST: STATE}
        batch = freeze(before, DAY, STAMP, [BUY], states, FEES)
        states.clear()
        a, b = matched(batch), matched(batch, replace(PRINT, close=9))
        c = matched(batch, replace(PRINT, price=11, volume_shares=200000))
        self.assertEqual(a.fills, b.fills)
        self.assertNotEqual(a.account.equity, b.account.equity)
        self.assertEqual(a.plan, c.plan)
        self.assertEqual(c.fills[0].shares, 0)
        self.assertEqual(before, start())
        with self.assertRaises(ValueError):
            matched(replace(batch, terms=FREE))

    def test_blocked_and_partial_exits_keep_quantity_and_do_not_release_cash(self):
        for bar, reason in [
            (replace(PRINT, price=9), "limit_down"),
            (replace(PRINT, price="9.80"), "limit_not_crossed"),
            (replace(PRINT, suspended=True), "suspended"),
            (None, "missing_auction"),
        ]:
            result = matched(plan(holding(), (SELL,)), bar)
            self.assertEqual(result.fills[0].reason, reason)
            self.assertEqual(result.account.cash, 7000)
            self.assertEqual(result.account.positions[0].pending_exit, 300)
        cap = replace(STATE, sellable_shares=230)
        result = matched(plan(holding(), (SELL,), cap), replace(PRINT, volume_shares=19999))
        self.assertEqual((result.fills[0].order.shares, result.fills[0].shares), (200, 100))
        pos = result.account.positions[0]
        self.assertEqual((pos.shares, pos.pending_exit), (200, 200))
        self.assertEqual(result.account.cash, D("7993.49"))
        self.assertEqual(
            plan(holding(), (SELL,), replace(STATE, sellable_shares=0)).orders[0].reason, "not_sellable"
        )

    def test_missing_close_is_marked_stale_even_on_entry_day(self):
        result = matched(plan(), replace(PRINT, close=None))
        self.assertEqual(result.mark_issues, ((FIRST, "missing_or_invalid_close"),))
        self.assertEqual(result.account.stale_value, 3000)
        self.assertEqual(result.account.stress_equity, result.account.cash)
        self.assertTrue(result.account.increase_blocked)

    def test_dividend_or_split_without_proof_quarantines_and_never_invents_shares(self):
        result = matched(plan(holding(), (SELL,)), replace(PRINT, reference=9, close=9, price=9))
        self.assertEqual(result.fills[0].reason, "reference_changed")
        pos = result.account.positions[0]
        self.assertEqual((pos.mark, pos.shares, pos.pending_exit), (10, 300, 300))
        self.assertTrue(pos.quarantined)
        self.assertEqual((result.account.cash, result.account.stress_equity), (7000, 7000))
        nxt = freeze(
            result.account,
            NEXT,
            DAY + "T21:00+08:00",
            (SELL,),
            {FIRST: replace(STATE, day=NEXT, available_at=DAY + "T20:00+08:00")},
            FEES,
        )
        self.assertEqual(nxt.orders[0].reason, "quarantined")

    def test_drawdown_gate_includes_initial_cash_and_survives_restart_and_recovery(self):
        for close, breached in [(9, False), ("8.99", True)]:
            state = replace(STATE, limit_down=8, limit_up=12)
            account = holding(cash=0, shares=1000)
            marked = matched(plan(account, (), state), replace(PRINT, limit_down=8, limit_up=12, close=close))
            prior = Account.from_dict(json.loads(json.dumps(marked.account.to_dict())))
            self.assertEqual(prior.peak, 10000)
            self.assertEqual(prior.risk_rejected, breached)
            self.assertTrue(prior.increase_blocked)
            fresh = replace(state, day=NEXT, available_at=DAY + "T18:00+08:00", reference=close)
            batch = freeze(
                prior,
                NEXT,
                DAY + "T20:00+08:00",
                [SELL, replace(BUY, code=SECOND)],
                {FIRST: fresh, SECOND: fresh},
                FREE,
            )
            self.assertEqual(batch.orders[1].reason, "drawdown_limit")
            recovered = matched(batch, replace(PRINT, day=NEXT, limit_down=8, limit_up=12, reference=close))
            self.assertEqual(recovered.fills[0].shares, 300)
            self.assertEqual(recovered.account.drawdown, 0)
            self.assertEqual(recovered.account.max_drawdown, prior.max_drawdown)
            self.assertEqual(recovered.account.risk_rejected, breached)

    def test_json_restore_and_tamper_protection(self):
        account = matched(plan(holding(), (SELL,)), replace(PRINT, volume_shares=10000)).account
        checkpoint = json.loads(json.dumps(account.to_dict()))
        restored = Account.from_dict(checkpoint)
        self.assertEqual(account, restored)
        fresh = replace(STATE, day=NEXT, available_at=DAY + "T20:00+08:00")
        outcomes = []
        for source in (account, restored):
            batch = freeze(
                source, NEXT, DAY + "T21:00+08:00", [replace(SELL, shares=200)], {FIRST: fresh}, FEES
            )
            outcomes.append(matched(batch, replace(PRINT, day=NEXT)))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertFalse(outcomes[0].account.positions)
        checkpoint["account"]["cash"] = "20000"
        with self.assertRaises(ValueError):
            Account.from_dict(checkpoint)

    def test_invalid_inputs_cannot_create_plausible_fills(self):
        for build in (
            lambda: start(0),
            lambda: start("nan"),
            lambda: start(True),
            lambda: start(mode="live"),
            lambda: replace(FEES, participation=0),
            lambda: replace(FEES, transfer=-1),
            lambda: replace(BUY, limit_price="1.001"),
            lambda: replace(BUY, shares=-1),
            lambda: replace(BUY, code="bad"),
            lambda: replace(BUY, shares=True),
            lambda: replace(STATE, limit_down=11),
            lambda: replace(STATE, is_st=0),
            lambda: replace(STATE, available_at="2026-12-01"),
            lambda: replace(PRINT, price="Infinity"),
            lambda: replace(PRINT, volume_shares=1.5),
            lambda: replace(PRINT, volume_shares=-1),
            lambda: replace(holding(), peak=9999),
            lambda: replace(holding(), max_drawdown=2),
            lambda: plan(intents=(BUY, BUY)),
            lambda: settle(plan(), {FIRST: STATE}),
        ):
            with self.subTest(build=build), self.assertRaises(ValueError):
                build()
