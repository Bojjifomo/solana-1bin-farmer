"""Paper fill model: dilution, latency, itemised costs and independent replay (pure, offline)."""
from __future__ import annotations

import random
import unittest
from dataclasses import replace

from unittest import mock

from farmer.core.backtester import replay_tape
from farmer.core.engine import FarmerEngine, FarmerTask
from farmer.core.paper_sim import (BIN_ARRAY_RENT_SOL, CostModel, INPUT_ONLY, ONLY_Y, OOR_POLICIES, PROFIT_EXIT_MODES,
                                   Observation, PaperCycle, bin_array_rent, bin_from_anchor, crossing_fill,
                                   detect_oor, exit_quote, fee_asset, is_bear_trend, is_peak_drawdown, is_risk_exit,
                                   observation_from_chain, oor_policy_rules, profit_exit_rules, quote_price_sol,
                                   reentry_cooldown_sec, update_trend_ema)

T0 = 1_800_000_000.0
STEP = 100
PARAMS = {"bins": 1, "rebalance_delay_sec": 0, "min_oos_bins": 1, "max_consecutive_down_flips": 50,
          "max_hold_hours": 100, "stop_loss_pct": -90.0}


def obs(ts, active, *, frac=0.5, depth=4.0, base_price=0.001, tax=0.0, verified=True, **kw):
    """Pool at normalized bin `active`, with `frac` of the active bin still in SOL."""
    bins = {i: {"sol": depth if i < active else depth * frac if i == active else 0.0, "total": depth}
            for i in range(active - 8, active + 9)}
    fields = dict(ts=T0 + ts, pool="POOL", token_mint="MINT", active_bin=active, price=base_price * 1.01 ** active,
                  bin_step_bps=STEP, base_fee_pct=2.0, effective_fee_pct=4.0, protocol_fee_pct=10.0,
                  fee_mode=INPUT_ONLY, tax_pct=tax, bins=bins, verified=verified)
    return Observation(**{**fields, **kw})


def opened(costs=CostModel(), first=None, **params):
    cycle = PaperCycle("c1", "Av1", costs.label, "POOL", "TKN", "MINT", 0.5, {**PARAMS, **params}, T0)
    cycle.schedule("OPEN", T0, costs)
    first = first or obs(13, 0)
    assert cycle.step(first, costs) == "opened"
    return cycle


def walk(seed, costs, steps=160, **kw):
    rng, active, ts = random.Random(seed), 0, 13.0
    cycle = opened(costs, obs(ts, 0, **kw))
    for _ in range(steps):
        ts += rng.uniform(8, 14)
        active += rng.choice((-2, -1, -1, 0, 0, 1, 1, 2))
        cycle.step(obs(ts, active, frac=rng.random(), **kw), costs)
    if cycle.status == "OPEN":
        cycle.schedule("CLOSE", T0 + ts, costs, "end")
        cycle.step(obs(ts + 13, active, **kw), costs)
    return cycle


class TestFees(unittest.TestCase):
    def test_full_crossing_pays_own_capital_only_whatever_the_depth(self):
        for depth in (0.01, 4.0, 5000.0):
            cycle = opened(first=obs(13, 0, depth=depth))
            cycle.step(obs(25, -2, depth=depth), CostModel())
            self.assertAlmostEqual(cycle.gross_fee_sol, 0.5 * 0.04 * 0.9, places=12)

    def test_partial_fill_is_diluted_by_observed_depth(self):
        cycle = opened(first=obs(13, 0, depth=4.0))
        cycle.step(obs(25, -1, frac=0.75, depth=4.0), CostModel())
        moved = 0.25 * 4.0 / 4.5 * 0.5
        self.assertAlmostEqual(cycle.gross_fee_sol, moved * 0.036, places=12)
        self.assertLess(cycle.gross_fee_sol, 0.25 * 0.5 * 0.036)

    def test_price_that_never_trades_the_bin_earns_nothing(self):
        cycle = opened()
        for i in range(10):
            cycle.step(obs(25 + i * 10, 0, frac=i / 10), CostModel())
        self.assertEqual(cycle.gross_fee_sol, 0.0)

    def test_unseen_chatter_is_reported_but_never_credited(self):
        cycle = opened()
        cycle.step(obs(25, -1, frac=1.0, volume_30m_sol=900.0), CostModel())
        cycle.step(obs(35, -1, frac=1.0, volume_30m_sol=900.0), CostModel())
        self.assertEqual(cycle.gross_fee_sol, 0.0)
        self.assertGreater(cycle.unscored_chatter_sol, 0.0)

    def test_missing_fee_earns_zero_and_excludes_the_cycle(self):
        for gone in ("effective_fee_pct", "protocol_fee_pct"):
            cycle = opened()
            cycle.step(obs(25, -2, **{gone: None}), CostModel())
            self.assertEqual(cycle.gross_fee_sol, 0.0)
            self.assertIn("fee_unobserved", cycle.flags)

    def test_fee_uses_the_lower_surrounding_quote_and_stress_drops_variable_fee(self):
        cycle = opened()
        cycle.step(obs(25, -2, effective_fee_pct=9.0), CostModel())
        self.assertAlmostEqual(cycle.gross_fee_sol, 0.5 * 0.04 * 0.9)
        stress = CostModel.from_config({}, "1.5")
        cycle = opened(stress)
        cycle.step(obs(26, -2, effective_fee_pct=9.0), stress)
        self.assertAlmostEqual(cycle.gross_fee_sol, 0.5 * 0.02 * 0.9)

    def test_fee_asset_follows_the_sdk_fee_mode(self):
        self.assertEqual(fee_asset("buy", INPUT_ONLY, False), "tok")
        self.assertEqual(fee_asset("sell", INPUT_ONLY, False), "sol")
        self.assertEqual(fee_asset("buy", ONLY_Y, False), "sol")
        self.assertEqual(fee_asset("sell", ONLY_Y, True), "tok")
        for side in ("buy", "sell"):
            self.assertEqual(fee_asset(side, None, False), fee_asset(side, INPUT_ONLY, False))
        self.assertIn("fee_mode_assumed_input", opened(first=obs(13, 0, fee_mode=None)).flags)

    def test_single_task_fill_needs_observed_fee_and_depth(self):
        self.assertIsNone(crossing_fill(None, 0.5))
        self.assertIsNone(crossing_fill(obs(0, 0, effective_fee_pct=None), 0.5))
        fill = crossing_fill(obs(0, 0), 0.5)
        self.assertAlmostEqual(fill["volume_sol"] * fill["share"], 0.5)


class TestLatency(unittest.TestCase):
    def test_lag_is_seeded_and_bounded(self):
        lags = [CostModel().lag(f"x{i}") for i in range(200)]
        self.assertTrue(all(6 <= v <= 12 for v in lags))
        self.assertGreater(max(lags) - min(lags), 4)
        self.assertEqual(CostModel().lag("a"), CostModel().lag("a"))
        self.assertEqual(CostModel.from_config({}, "1.5").lag("a"), 12)

    def test_rebalance_lands_later_at_the_new_price(self):
        cycle = opened()
        self.assertEqual(cycle.step(obs(25, -2), CostModel()), "rebalance_requested")
        self.assertEqual(cycle.step(obs(30, -3), CostModel()), "landing")
        self.assertEqual(cycle.side, "BID_SOL")
        self.assertEqual(cycle.step(obs(38, -4), CostModel()), "rebalanced_to_ask")
        self.assertEqual(cycle.bins[0]["id"], -3)

    def test_price_returning_in_flight_costs_a_failed_transaction(self):
        first = obs(13, 0, fee_mode=ONLY_Y)
        cycle = opened(first=first)
        cycle.step(obs(25, -2, fee_mode=ONLY_Y), CostModel())
        before = cycle.tx_sol
        self.assertEqual(cycle.step(obs(38, 1, fee_mode=ONLY_Y), CostModel()), "leg_reverted")
        self.assertGreater(cycle.tx_sol, before)
        self.assertEqual(cycle.rebalances, 0)

    def test_bounce_with_token_fees_strands_principal_like_the_live_executor(self):
        cycle = opened()
        cycle.step(obs(25, -2), CostModel())
        self.assertEqual(cycle.step(obs(38, 1), CostModel()), "rebalanced_to_ask")
        self.assertGreater(cycle.idle_sol, 0.49)

    def test_stop_loss_exits_at_the_delayed_price_not_the_trigger(self):
        cycle = opened(stop_loss_pct=-5.0, rebalance_delay_sec=600)
        self.assertEqual(cycle.step(obs(25, -10), CostModel()), "close_requested")
        self.assertEqual(cycle.step(obs(38, -30), CostModel()), "closed")
        self.assertIn("SL hit", cycle.close_reason)
        self.assertLess(cycle.net_sol / 0.5, -0.2)

    def test_open_never_lands_on_unverified_data(self):
        cycle = PaperCycle("c", "Av1", "1.0", "POOL", "T", "MINT", 0.5, PARAMS, T0)
        cycle.schedule("OPEN", T0, CostModel())
        self.assertEqual(cycle.step(obs(20, 0, verified=False), CostModel()), "landing")
        self.assertEqual(cycle.step(obs(200, 0, verified=False), CostModel()), "abandoned")

    def test_long_gap_and_lost_pool_are_flagged(self):
        cycle = opened()
        cycle.step(obs(500, 0), CostModel())
        self.assertIn("observation_gap", cycle.flags)
        cycle.expire(T0 + 9000, CostModel())
        self.assertEqual(cycle.status, "CLOSED")

    def test_stale_or_repeated_observation_is_ignored(self):
        cycle = opened()
        self.assertEqual(cycle.step(obs(13, -5), CostModel()), "none")


class TestExits(unittest.TestCase):
    def test_exit_pays_the_monopoly_route_fee_then_walks_depth(self):
        market = obs(0, 0, depth=1.0)
        small = exit_quote(0.01 / market.price, market, 3.0)
        large = exit_quote(3.0 / market.price, market, 3.0)
        self.assertAlmostEqual(small["route_fee"], 0.01 * 0.04)
        self.assertAlmostEqual(small["impact"], 0.0)
        self.assertGreater(large["impact"] / 3.0, 0.005)
        self.assertEqual(exit_quote(50 / market.price, market, 3.0)["depth"], "exhausted")

    def test_missing_depth_charges_full_slippage(self):
        market = obs(0, 0, bins=None)
        quote = exit_quote(1 / market.price, market, 3.0)
        self.assertEqual(quote["depth"], "missing")
        self.assertAlmostEqual(quote["cost"], 0.04 + 0.96 * 0.03)

    def test_transfer_tax_applies_to_every_transfer(self):
        clean, taxed = opened(), opened(first=obs(13, 0, tax=5.0))
        for cycle, tax in ((clean, 0.0), (taxed, 5.0)):
            cycle.step(obs(25, -2, tax=tax), CostModel())
            cycle.step(obs(38, -2, tax=tax), CostModel())
        value = clean.totals()[1] * obs(38, -2).price
        self.assertAlmostEqual(taxed.tax_sol, value * (1 - 0.95**2), places=9)

    def test_bin_array_rent_only_when_seen_empty_and_flagged_when_unseen(self):
        market = obs(0, 0)
        self.assertEqual(bin_array_rent(market, [-1]), (0.0, True))
        empty = {i: {"sol": 0.0, "total": 0.0 if i < 0 else 4.0} for i in range(-8, 9)}
        self.assertEqual(bin_array_rent(replace(market, bins=empty), [-1]), (BIN_ARRAY_RENT_SOL, True))
        self.assertEqual(bin_array_rent(market, [-80])[1], False)
        self.assertEqual(bin_array_rent(replace(market, bins=None), [-1]), (0.0, False))

    def test_open_position_is_valued_after_exit_costs(self):
        cycle = opened()
        cycle.step(obs(25, -2), CostModel())
        before = cycle.to_dict()
        self.assertLess(cycle.exit_value(CostModel(), obs(25, -2)), cycle.mark(obs(25, -2).price))
        self.assertEqual(cycle.to_dict(), before)


class TestAccounting(unittest.TestCase):
    def test_replay_tape_and_waterfall_agree_on_random_paths(self):
        for label in ("1.0", "1.5"):
            costs = CostModel.from_config({}, label)
            for seed in range(25):
                kw = {"tax": (0.0, 3.0)[seed % 2], "fee_mode": (INPUT_ONLY, ONLY_Y, None)[seed % 3],
                      "sol_is_x": seed % 4 == 0, "depth": (0.2, 4.0, 60.0)[seed % 3]}
                with self.subTest(label=label, seed=seed):
                    cycle = walk(seed, costs, **kw)
                    self.assertEqual(cycle.status, "CLOSED")
                    self.assertGreater(cycle.rebalances, 0)
                    report = replay_tape(cycle.fills)
                    self.assertEqual(report["status"], "scored", report)
                    self.assertAlmostEqual(report["cycles"][0]["net_sol"], cycle.net_sol, delta=1e-8)
                    w = cycle.waterfall()
                    parts = w["gross_fee_sol"] - sum(w[k] for k in (
                        "adverse_markout_sol", "priority_and_tx_fee_sol", "exit_slippage_sol", "transfer_tax_sol",
                        "rent_friction_sol", "bin_array_rent_sol"))
                    self.assertAlmostEqual(parts, w["true_net_pnl_sol"], places=12)

    def test_stress_is_worse_on_average(self):
        real = sum(walk(s, CostModel()).net_sol for s in range(20))
        stress = sum(walk(s, CostModel.from_config({}, "1.5")).net_sol for s in range(20))
        self.assertLess(stress, real)

    def test_no_fees_means_no_edge(self):
        """Guards against phantom profit: without fees a maker only pays for adverse selection."""
        zero = {"effective_fee_pct": 0.0, "base_fee_pct": 0.0}
        results = [walk(s, CostModel(), steps=60, **zero) for s in range(150)]
        self.assertTrue(all(c.gross_fee_sol == 0 for c in results))
        self.assertLess(sum(c.net_sol for c in results) / len(results), -sum(c.tx_sol for c in results) / len(results))

    def test_state_survives_a_restart(self):
        import json
        cycle = opened()
        cycle.step(obs(25, -2), CostModel())
        copy = PaperCycle.from_dict(json.loads(json.dumps(cycle.to_dict())))
        for c in (cycle, copy):
            c.step(obs(38, -3), CostModel())
        self.assertEqual(copy.to_dict(), cycle.to_dict())

    def test_crowding_exit_and_anti_freefall(self):
        cycle = opened(crowding_drop_pct=35.0, rebalance_delay_sec=600)
        self.assertEqual(cycle.step(obs(25, 0, depth=20.0), CostModel()), "close_requested")
        self.assertIn("crowding_exit", cycle.pending_leg["reason"])
        cycle = opened(max_consecutive_down_flips=1)
        cycle.step(obs(25, -2), CostModel())
        cycle.step(obs(38, -2), CostModel())
        cycle.step(obs(50, -2), CostModel())
        self.assertIn("Anti-freefall", cycle.pending_leg["reason"])


class TestCoordinates(unittest.TestCase):
    def test_oor_rule_matches_the_live_engine(self):
        for side in ("BID_SOL", "ASK_TOKEN"):
            for shift in (1, 2, 3):
                for active in range(-12, 13):
                    task = FarmerTask(task_id="t", pool="p", symbol="s", token_mint="m", bin_step_bps=100,
                                      base_fee_pct=1.0, side=side, active_bin_id=active,
                                      lower_bin_id=-2, upper_bin_id=0, min_oos_bins=shift)
                    self.assertEqual(detect_oor(side, active, -2, 0, shift), FarmerEngine._detect_oor(None, task))

    def test_sol_as_x_is_flipped(self):
        chain = {"ok": True, "pool": "P", "tokenMint": "M", "binStep": 100, "solIsX": True, "activeBinId": 40,
                 "activePrice": 500.0, "observedAt": T0, "baseFeePct": 1, "effectiveFeePct": 2, "protocolFeePct": 5,
                 "bins": [{"binId": i, "solAmt": 1.0 if i > 40 else 0.0, "totalSolEq": 1.0} for i in range(36, 45)]}
        kw = dict(pool="P", token_mint="M", bin_step_bps=100, now=T0 + 1)
        seen = observation_from_chain(chain, **kw)
        self.assertEqual((seen.active_bin, seen.price), (-40, 1 / 500))
        self.assertEqual(seen.bins[-41]["sol"], 1.0)
        self.assertEqual(quote_price_sol(500, True), 1 / 500)
        for bad in ({"pool": "X"}, {"tokenMint": "X"}, {"binStep": 1}, {"activePrice": 0}, {"bins": []},
                    {"ok": False}, {"observedAt": T0 + 60}):
            self.assertIsNone(observation_from_chain({**chain, **bad}, **kw))

    def test_slow_drift_is_not_rounded_away(self):
        price, bin_id = 1.0, 0
        for _ in range(40):
            price *= 0.99
            bin_id = bin_from_anchor(price, 1.0, 0, 250)
        self.assertEqual(bin_id, -16)


class TestLabStrategyPrimitives(unittest.TestCase):
    def test_asymmetric_oor_policy_and_recenter_ask_down_flips(self):
        self.assertIn("asym_b1_a3", OOR_POLICIES)
        self.assertEqual(oor_policy_rules({"oor_policy": "asym_b1_a3"}), (2, 1, 3, True))
        self.assertEqual(oor_policy_rules({"oor_policy": "asym_b1_hold"}), (2, 1, None, True))
        self.assertEqual(oor_policy_rules({"min_oos_bins": 2}), (2, 2, 2, False))

        self.assertIsNone(detect_oor("BID_SOL", -1, -1, -1, 2, 1, recenter_bid_bins=1, recenter_ask_bins=3))
        self.assertEqual(detect_oor("BID_SOL", -2, -1, -1, 2, 1, recenter_bid_bins=1, recenter_ask_bins=3), "TO_ASK")
        self.assertEqual(detect_oor("BID_SOL", 1, -1, -1, 2, 1, recenter_bid_bins=1, recenter_ask_bins=3), "RECENTER_BID")
        self.assertIsNone(detect_oor("ASK_TOKEN", -2, 1, 1, 2, 1, recenter_bid_bins=1, recenter_ask_bins=3))
        self.assertEqual(detect_oor("ASK_TOKEN", -3, 1, 1, 2, 1, recenter_bid_bins=1, recenter_ask_bins=3), "RECENTER_ASK")
        self.assertIsNone(detect_oor("ASK_TOKEN", -20, 1, 1, 2, 1, recenter_bid_bins=1, recenter_ask_bins=None))

        cycle = opened(oor_policy="asym_b1_a3", max_consecutive_down_flips=2)
        self.assertEqual(cycle.step(obs(25, -1), CostModel()), "hold")
        self.assertEqual(cycle.step(obs(35, -2), CostModel()), "rebalance_requested")
        self.assertEqual(cycle.step(obs(48, -2), CostModel()), "rebalanced_to_ask")
        self.assertEqual((cycle.bins[0]["id"], cycle.down_flips), (-1, 1))
        self.assertEqual(cycle.step(obs(60, -4), CostModel()), "hold")
        self.assertEqual(cycle.step(obs(70, -5), CostModel()), "rebalance_requested")
        self.assertEqual(cycle.step(obs(83, -5), CostModel()), "rebalanced_to_ask")
        self.assertEqual(cycle.down_flips, 2)
        self.assertEqual(cycle.step(obs(95, -5), CostModel()), "close_requested")
        self.assertIn("Anti-freefall", cycle.pending_leg["reason"])

        legacy = opened(min_oos_bins=1, max_consecutive_down_flips=2)
        self.assertEqual(legacy.step(obs(25, -2), CostModel()), "rebalance_requested")
        self.assertEqual(legacy.step(obs(38, -2), CostModel()), "rebalanced_to_ask")
        self.assertEqual(legacy.step(obs(50, -3), CostModel()), "rebalance_requested")
        self.assertEqual(legacy.step(obs(63, -3), CostModel()), "rebalanced_to_ask")
        self.assertEqual(legacy.down_flips, 1)

    def test_causal_ema_bear_trend_exit(self):
        self.assertEqual(update_trend_ema(None, 0.0, 1.0, 100.0, 30.0), 1.0)
        decayed = update_trend_ema(1.0, 100.0, 0.5, 1900.0, 30.0)
        self.assertTrue(0.6 < decayed < 0.7)
        self.assertTrue(is_bear_trend(0.81, 1.0, 18.0))
        self.assertFalse(is_bear_trend(0.83, 1.0, 18.0))
        for disabled in (None, 0.0, 100.0, 120.0):
            self.assertFalse(is_bear_trend(0.1, 1.0, disabled))

        cycle = opened(ema_window_min=30.0, bear_ema_drop_pct=18.0, stop_loss_pct=-90.0)
        self.assertEqual(cycle.step(obs(25, -25), CostModel()), "close_requested")
        self.assertIn("Bear trend breakdown", cycle.pending_leg["reason"])
        self.assertEqual(cycle.step(obs(38, -25), CostModel()), "closed")
        self.assertTrue(is_risk_exit(cycle.close_reason))

    def test_sol_tp_adapt120_gates_profit_disables_tsl_and_adapts_cooldown(self):
        self.assertIn("sol_tp_adapt120", PROFIT_EXIT_MODES)
        params = {"profit_exit_mode": "sol_tp_adapt120", "trailing_stop_trigger_pct": 10.0, "trailing_stop_drop_pct": 5.0}
        self.assertEqual(profit_exit_rules(params), (True, None, None))
        self.assertEqual(reentry_cooldown_sec(params, 3600.0, 0.05, "TP hit (+205.0% >= 200.0%)"), 60.0)
        self.assertEqual(reentry_cooldown_sec(params, 3600.0, 0.01, "Bear trend breakdown (-19.0% vs 30m EMA)"), 7200.0)
        self.assertEqual(reentry_cooldown_sec(params, 3600.0, -0.05, "SL hit (-10.5% <= -10.0%)"), 7200.0)
        self.assertEqual(reentry_cooldown_sec({"profit_exit_mode": "mtm_tsl5"}, 3600.0, -0.05, "SL hit"), 3600.0)

        # Profit exit is gated while principal is still held in tokens, then fires once converted back to SOL.
        gated = opened(profit_exit_mode="sol_tp_adapt120", take_profit_pct=2.0, offset=3, rebalance_delay_sec=0)
        self.assertEqual(gated.step(obs(25, -4), CostModel()), "rebalance_requested")
        self.assertEqual(gated.step(obs(38, -4), CostModel()), "rebalanced_to_ask")
        self.assertEqual(gated.step(obs(50, -2), CostModel()), "hold")
        self.assertEqual(gated.step(obs(60, 0), CostModel()), "close_requested")
        self.assertIn("TP hit", gated.pending_leg["reason"])

        # Trailing stop-loss fires under mtm_tsl5 but stays disabled under sol_tp_adapt120.
        common = dict(take_profit_pct=200.0, trailing_stop_trigger_pct=1.0, trailing_stop_drop_pct=0.5,
                      rebalance_delay_sec=600)
        mtm = opened(profit_exit_mode="mtm_tsl5", **common)
        adapt = opened(profit_exit_mode="sol_tp_adapt120", **common)
        for ts, active in ((25, -2), (35, 30)):
            mtm.step(obs(ts, active), CostModel())
            adapt.step(obs(ts, active), CostModel())
        self.assertEqual(mtm.step(obs(45, 0), CostModel()), "close_requested")
        self.assertIn("TSL hit", mtm.pending_leg["reason"])
        self.assertEqual(adapt.step(obs(45, 0), CostModel()), "hold")

    def test_peak_drawdown_rule_and_disabled_at_100(self):
        self.assertTrue(is_peak_drawdown(8.0, 20.0, 10.0))
        self.assertFalse(is_peak_drawdown(9.0, 20.0, 10.0))
        for disabled in (None, 0.0, 100.0, 150.0):
            self.assertFalse(is_peak_drawdown(-50.0, 20.0, disabled))

        active_dd = opened(peak_dd_pct=10.0, rebalance_delay_sec=600)
        disabled_dd = opened(peak_dd_pct=100.0, rebalance_delay_sec=600)
        for cycle in (active_dd, disabled_dd):
            cycle.step(obs(25, -2), CostModel())
        self.assertEqual(active_dd.step(obs(35, -15), CostModel()), "close_requested")
        self.assertIn("Peak drawdown cut", active_dd.pending_leg["reason"])
        self.assertEqual(disabled_dd.step(obs(35, -15), CostModel()), "oor_waiting")

    def test_lab_strategy_replay_tape_agreement(self):
        lab_params = {
            "oor_policy": "asym_b1_a3", "take_profit_pct": 200.0, "max_hold_hours": 24.0,
            "ema_window_min": 30.0, "bear_ema_drop_pct": 18.0, "profit_exit_mode": "sol_tp_adapt120",
            "peak_dd_pct": 100.0, "max_consecutive_down_flips": 5, "stop_loss_pct": -10.0,
        }
        with mock.patch.dict("farmer.tests.test_paper_sim.PARAMS", **lab_params):
            for label in ("1.0", "1.5"):
                costs = CostModel.from_config({}, label)
                for seed in range(10):
                    with self.subTest(label=label, seed=seed):
                        cycle = walk(seed, costs, steps=120)
                        self.assertEqual(cycle.status, "CLOSED")
                        report = replay_tape(cycle.fills)
                        self.assertEqual(report["status"], "scored", report)
                        self.assertAlmostEqual(report["cycles"][0]["net_sol"], cycle.net_sol, delta=1e-8)


if __name__ == "__main__":
    unittest.main()
