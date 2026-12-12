import datetime
import json
import math
import unittest

from quant import (
    apply_drift_haircut,
    compute_odds_drift_retention,
    evaluate_prediction_options,
    fractional_kelly_fixed_odds,
    optimize_plaza_bet_with_calc,
    parse_hours_to_close,
    parse_pool_coins,
)


class TestQuantBoundaries(unittest.TestCase):
    def test_parse_pool_coins_boundaries(self) -> None:
        self.assertEqual(parse_pool_coins(None), 0.0)  # type: ignore[arg-type]
        self.assertEqual(parse_pool_coins("-500"), 0.0)
        self.assertEqual(parse_pool_coins("0"), 0.0)
        self.assertEqual(parse_pool_coins("9" * 400), 0.0)  # Overflow -> inf -> 0.0
        self.assertEqual(parse_pool_coins("2.5\u4e07"), 25000.0)
        self.assertEqual(parse_pool_coins("1,234,567"), 1234567.0)

    def test_parse_hours_to_close_boundaries(self) -> None:
        # Year rollover: scanning Dec 28 for Jan 2 close
        dec_ts = datetime.datetime(2026, 12, 28, 12, 0, 0).timestamp()
        hrs = parse_hours_to_close("1\u67082\u65e5 12:00", now_ts=dec_ts)
        self.assertAlmostEqual(hrs or 0.0, 120.0, places=2)

        # Millisecond timestamp
        ms_target = str(int((dec_ts + 7200) * 1000))
        self.assertAlmostEqual(parse_hours_to_close(ms_target, now_ts=dec_ts) or 0.0, 2.0, places=2)

        # Invalid calendar dates and non-finite now_ts
        self.assertIsNone(parse_hours_to_close("2\u670830\u65e5 12:00", now_ts=dec_ts))
        self.assertIsNone(parse_hours_to_close("2026-02-30 12:00:00", now_ts=dec_ts))
        self.assertIsNone(parse_hours_to_close("2026-12-30 12:00:00", now_ts=math.nan))
        self.assertIsNone(parse_hours_to_close("2026-12-30 12:00:00", now_ts=math.inf))

    def test_drift_retention_handles_non_finite_and_negative(self) -> None:
        # NaN/Inf/negative pool must NOT fall through to deep-pool factor 1.0
        for bad_pool in (math.nan, math.inf, -math.inf, -100.0, 0.0):
            ret, _ = compute_odds_drift_retention(pool_coins=bad_pool, hours_to_close=4.0)
            self.assertAlmostEqual(ret, round(0.85 * 0.98, 3), places=3)

        # NaN/Inf/None hours treated conservatively as 0.85
        for bad_hrs in (None, math.nan, math.inf, -math.inf):
            ret, _ = compute_odds_drift_retention(pool_coins=2_000_000.0, hours_to_close=bad_hrs)
            self.assertAlmostEqual(ret, 0.85, places=3)

        # Negative hours clamped to 0.0
        ret_neg, reason = compute_odds_drift_retention(pool_coins=2_000_000.0, hours_to_close=-5.0)
        self.assertAlmostEqual(ret_neg, 0.98, places=3)
        self.assertIn("0.0h", reason)

    def test_apply_drift_haircut_boundaries(self) -> None:
        self.assertEqual(apply_drift_haircut(0.0, 0.8), 0.0)
        self.assertEqual(apply_drift_haircut(-2.0, 0.8), 0.0)
        self.assertEqual(apply_drift_haircut(math.nan, 0.8), 0.0)
        self.assertEqual(apply_drift_haircut(math.inf, 0.8), 0.0)
        self.assertEqual(apply_drift_haircut(0.85, 0.5), 0.85)  # Trap preserved
        self.assertEqual(apply_drift_haircut(1.0, 0.5), 1.0)
        self.assertEqual(apply_drift_haircut(3.0, math.nan), 1.0)  # Fail-safe no excess
        self.assertEqual(apply_drift_haircut(3.0, -0.5), 1.0)  # Clamped retention=0
        self.assertEqual(apply_drift_haircut(3.0, 1.5), 3.0)  # Clamped retention=1

    def test_fractional_kelly_extreme_boundaries(self) -> None:
        # Probability 0 and negative -> 0
        self.assertEqual(fractional_kelly_fixed_odds(0.0, 3.0, 1000.0), 0)
        self.assertEqual(fractional_kelly_fixed_odds(-0.1, 3.0, 1000.0), 0)
        # Probability > 1 -> 0
        self.assertEqual(fractional_kelly_fixed_odds(1.0001, 3.0, 1000.0), 0)
        # NaN / Inf in every parameter -> 0
        self.assertEqual(fractional_kelly_fixed_odds(0.6, math.nan, 1000.0), 0)
        self.assertEqual(fractional_kelly_fixed_odds(0.6, math.inf, 1000.0), 0)
        self.assertEqual(fractional_kelly_fixed_odds(0.6, 2.5, math.nan), 0)
        self.assertEqual(fractional_kelly_fixed_odds(0.6, 2.5, math.inf), 0)
        self.assertEqual(fractional_kelly_fixed_odds(0.6, 2.5, 1000.0, kelly_fraction=math.nan), 0)
        self.assertEqual(fractional_kelly_fixed_odds(0.6, 2.5, 1000.0, max_bet_ratio=math.inf), 0)

        # Over-Kelly (>1.0) and max_bet_ratio (>1.0) are safely clamped to 1.0
        stake_clamped = fractional_kelly_fixed_odds(
            true_prob=0.90,
            decimal_odds=2.0,
            bankroll=100.0,
            kelly_fraction=5.0,
            max_bet_ratio=5.0,
            max_single_bet=500,
        )
        self.assertLessEqual(stake_clamped, 100)
        self.assertEqual(stake_clamped, 80)  # full Kelly raw_f = 0.80 -> 80 coins

        # max_bet_ratio must never be violated by 1-coin floor
        self.assertEqual(
            fractional_kelly_fixed_odds(
                true_prob=0.90,
                decimal_odds=2.5,
                bankroll=10.0,
                kelly_fraction=0.25,
                max_bet_ratio=0.01,  # 0.1 coins cap < 1
                max_single_bet=10,
            ),
            0,
        )

        # min_bet and max_single_bet truncation
        self.assertEqual(
            fractional_kelly_fixed_odds(0.60, 2.0, 100.0, kelly_fraction=0.25, min_bet=10, max_single_bet=50),
            0,  # Kelly wants 5 coins < min_bet 10
        )
        self.assertEqual(
            fractional_kelly_fixed_odds(0.80, 2.0, 100.0, kelly_fraction=0.25, min_bet=10, max_single_bet=12),
            10,  # capped by max_bet_ratio 0.10 -> 10 coins
        )
        self.assertEqual(
            fractional_kelly_fixed_odds(0.80, 2.0, 100.0, min_bet=20, max_single_bet=10),
            0,  # min_bet > max_single_bet
        )
        # Bool rejection
        self.assertEqual(
            fractional_kelly_fixed_odds(0.80, 2.0, 100.0, max_single_bet=True),  # type: ignore[arg-type]
            0,
        )

    def test_optimize_plaza_bet_zero_pool_malformed_and_dilution(self) -> None:
        # Zero pool / calc returns 0
        self.assertEqual(
            optimize_plaza_bet_with_calc(lambda *_: 0.0, 1, 1, 0.8, 500.0),
            (0, 0.0, 0.0),
        )
        # calc returns NaN / Inf / negative / None / raises
        for bad_fn in (
            lambda *_: math.nan,
            lambda *_: math.inf,
            lambda *_: -10.0,
            lambda *_: None,
            lambda *_: (_ for _ in ()).throw(RuntimeError("api down")),
        ):
            c, pred, odds = optimize_plaza_bet_with_calc(bad_fn, 1, 1, 0.8, 500.0)
            self.assertEqual(c, 0)
            self.assertEqual(pred, 0.0)
            self.assertEqual(odds, 0.0)

        # Non-finite drift_retention rejected
        self.assertEqual(
            optimize_plaza_bet_with_calc(lambda _p, _o, c: c * 2.5, 1, 1, 0.7, 500.0, drift_retention=math.nan),
            (0, 0.0, 0.0),
        )

        # Certainty p=1.0 handled cleanly without log(0) error
        c_cert, pred_cert, odds_cert = optimize_plaza_bet_with_calc(
            lambda _p, _o, c: c * 2.0, 1, 1, true_prob=1.0, bankroll=500.0, max_single_bet=40
        )
        self.assertEqual(c_cert, 40)
        self.assertAlmostEqual(odds_cert, 2.0)
        self.assertAlmostEqual(pred_cert, 80.0)

        # Small-pool self-dilution shrinks optimal bet compared to deep pool
        def shallow_pool(_p: int, _o: int, c: int) -> float:
            return c * ((100.0 + c) / (40.0 + c))

        def deep_pool(_p: int, _o: int, c: int) -> float:
            return c * 2.5

        c_shallow, _, _ = optimize_plaza_bet_with_calc(shallow_pool, 1, 1, 0.65, 1000.0, max_single_bet=100)
        c_deep, _, _ = optimize_plaza_bet_with_calc(deep_pool, 1, 1, 0.65, 1000.0, max_single_bet=100)
        self.assertGreater(c_shallow, 0)
        self.assertLess(c_shallow, c_deep)

    def test_evaluate_options_zero_pool_and_invalid_probs_json_safe(self) -> None:
        analyses = evaluate_prediction_options(
            predict_id=42,
            options=[
                {"opt_idx": 1, "opt_desc": "ZeroPool", "percent": 1.0},
                {"opt_idx": 2, "opt_desc": "BadProbNaN", "percent": 50.0},
                {"opt_idx": 3, "opt_desc": "BadProbOver1", "percent": 50.0},
            ],
            true_probs={1: 0.90, 2: math.nan, 3: 1.5},
            calc_fn=lambda _p, _o, _c: 0.0,
            bankroll=500.0,
            pool_coins=0.0,
            hours_to_close=math.nan,
        )
        self.assertEqual(len(analyses), 3)
        for a in analyses:
            self.assertEqual(a.tier, "PASS")
            self.assertEqual(a.recommended_coins, 0)
            # Must serialize to strict JSON (allow_nan=False)
            json.dumps(a.__dict__, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
