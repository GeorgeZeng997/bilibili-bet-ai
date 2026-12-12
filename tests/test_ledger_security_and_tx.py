import math
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from ledger import BetLedger


class TestLedgerTransactionsAndGuardrails(unittest.TestCase):
    def test_wal_busy_timeout_and_legacy_schema_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            # Create a legacy table missing idempotency_key and settled_at
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE bets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    predict_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    category TEXT DEFAULT '',
                    opt_idx INTEGER NOT NULL,
                    opt_desc TEXT NOT NULL,
                    coins INTEGER NOT NULL,
                    effective_odds REAL DEFAULT 0.0,
                    true_prob REAL DEFAULT 0.0,
                    ev_ratio REAL DEFAULT 0.0,
                    expected_return REAL DEFAULT 0.0,
                    reason TEXT DEFAULT '',
                    status TEXT DEFAULT 'PENDING',
                    actual_gain REAL DEFAULT 0.0
                )
                """
            )
            conn.execute(
                "INSERT INTO bets (created_at, source, predict_id, title, opt_idx, opt_desc, coins) "
                "VALUES (?, 'plaza', 77, 'Legacy', 1, 'Yes', 10)",
                (int(time.time()),),
            )
            conn.commit()
            conn.close()

            ledger = BetLedger(db_path=db_path, busy_timeout_ms=12000)
            with ledger._connect() as c:
                jm = c.execute("PRAGMA journal_mode;").fetchone()[0]
                bt = c.execute("PRAGMA busy_timeout;").fetchone()[0]
                fk = c.execute("PRAGMA foreign_keys;").fetchone()[0]
                cols = {row[1] for row in c.execute("PRAGMA table_info(bets)").fetchall()}

            self.assertEqual(str(jm).lower(), "wal")
            self.assertEqual(int(bt), 12000)
            self.assertEqual(int(fk), 1)
            self.assertIn("idempotency_key", cols)
            self.assertIn("settled_at", cols)
            # Legacy row preserved
            self.assertEqual(ledger.get_summary()["total_bets"], 1)

    def test_transaction_rollback_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = BetLedger(db_path=Path(tmp) / "ledger.db")
            with self.assertRaises(RuntimeError):
                with ledger._transaction() as conn:
                    conn.execute(
                        "INSERT INTO bets (created_at, source, predict_id, title, opt_idx, opt_desc, coins) "
                        "VALUES (?, 'plaza', 1, 'RollbackTest', 1, 'Yes', 10)",
                        (int(time.time()),),
                    )
                    raise RuntimeError("simulated crash")
            self.assertEqual(ledger.get_summary()["total_bets"], 0)

    def test_idempotency_key_prevents_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = BetLedger(db_path=Path(tmp) / "ledger.db")
            id1 = ledger.record_bet(
                "plaza", 100, "M100", 1, "Yes", coins=15, idempotency_key="order-abc-1"
            )
            id2 = ledger.record_bet(
                "plaza", 100, "M100", 1, "Yes", coins=15, idempotency_key="order-abc-1"
            )
            self.assertEqual(id1, id2)
            self.assertEqual(ledger.get_summary()["total_bets"], 1)
            self.assertTrue(ledger.has_idempotency_key("order-abc-1"))
            rec = ledger.get_bet_by_idempotency_key("order-abc-1")
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec["id"], id1)

            check = ledger.check_risk_guardrails(
                proposed_coins=15, bankroll=500.0, idempotency_key="order-abc-1"
            )
            self.assertFalse(check["allowed"])
            self.assertTrue(any("idempotency" in r.lower() for r in check["reasons"]))

    def test_concurrent_reservation_blocks_race_conditions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = BetLedger(db_path=Path(tmp) / "ledger.db")

            # Race 1: 8 concurrent workers using the SAME idempotency key -> strictly 1 allowed
            results_idem = []
            barrier1 = threading.Barrier(8)

            def worker_idem() -> None:
                barrier1.wait()
                res = ledger.reserve_bet_with_guardrails(
                    source="plaza",
                    predict_id=501,
                    title="Race1",
                    opt_idx=1,
                    opt_desc="A",
                    coins=10,
                    bankroll=500.0,
                    idempotency_key="same-key-501",
                )
                results_idem.append(res)

            threads = [threading.Thread(target=worker_idem) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            allowed_idem = [r for r in results_idem if r["allowed"]]
            self.assertEqual(len(allowed_idem), 1)
            self.assertTrue(ledger.confirm_reserved_bet(int(allowed_idem[0]["bet_id"])))

            # Race 2: 8 concurrent workers on same market with prevent_duplicate_pending=True -> strictly 1 allowed
            results_dup = []
            barrier2 = threading.Barrier(8)

            def worker_dup() -> None:
                barrier2.wait()
                res = ledger.reserve_bet_with_guardrails(
                    source="plaza",
                    predict_id=502,
                    title="Race2",
                    opt_idx=1,
                    opt_desc="A",
                    coins=10,
                    bankroll=500.0,
                    prevent_duplicate_pending=True,
                )
                results_dup.append(res)

            threads2 = [threading.Thread(target=worker_dup) for _ in range(8)]
            for t in threads2:
                t.start()
            for t in threads2:
                t.join()

            allowed_dup = [r for r in results_dup if r["allowed"]]
            self.assertEqual(len(allowed_dup), 1)

            # Cancel reservation frees duplicate lock
            bet_id_502 = int(allowed_dup[0]["bet_id"])
            self.assertTrue(ledger.cancel_reserved_bet(bet_id_502))
            self.assertFalse(ledger.has_pending_bet("plaza", 502))

            # Race 3: 8 concurrent workers competing for max_daily_coins=35 (10 already used -> max 2 more of 10)
            results_cap = []
            barrier3 = threading.Barrier(8)

            def worker_cap(idx: int) -> None:
                barrier3.wait()
                res = ledger.reserve_bet_with_guardrails(
                    source="plaza",
                    predict_id=600 + idx,
                    title=f"Cap{idx}",
                    opt_idx=1,
                    opt_desc="A",
                    coins=10,
                    bankroll=1000.0,
                    max_exposure_pct=1.0,
                    max_daily_coins=35,
                )
                results_cap.append(res)

            threads3 = [threading.Thread(target=worker_cap, args=(i,)) for i in range(8)]
            for t in threads3:
                t.start()
            for t in threads3:
                t.join()

            allowed_cap = [r for r in results_cap if r["allowed"]]
            self.assertEqual(len(allowed_cap), 2)
            self.assertEqual(ledger.get_daily_stats()["daily_staked_coins"], 30)

    def test_settlement_exact_rounding_void_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = BetLedger(db_path=Path(tmp) / "ledger.db")
            # 3 equal bets of 10 coins settling for 10.0 -> sum MUST be exactly 10.0000
            for _ in range(3):
                ledger.record_bet("plaza", 301, "ThreeWay", 1, "Yes", coins=10, true_prob=0.7)
            # Also a RESERVED bet on same predict_id must NOT be settled
            resv = ledger.reserve_bet_with_guardrails(
                source="plaza", predict_id=301, title="InFlight", opt_idx=1, opt_desc="Yes", coins=10
            )
            self.assertTrue(resv["allowed"])

            updated = ledger.update_settlement(301, "won", 10.0, source="plaza", settled_at=1700000000)
            self.assertEqual(updated, 3)

            rows = [r for r in ledger.list_bets(limit=10) if r["status"] == "WON"]
            self.assertEqual(len(rows), 3)
            self.assertAlmostEqual(sum(r["actual_gain"] for r in rows), 10.0, places=6)
            # Original settled_at preserved on idempotent re-sync
            ledger.update_settlement(301, "WON", 10.0, source="plaza", settled_at=1800000000)
            rows2 = [r for r in ledger.list_bets(limit=10) if r["status"] == "WON"]
            self.assertTrue(all(r["settled_at"] == 1700000000 for r in rows2))

            # VOID settlement does not distort win rate or Brier calibration
            ledger.record_bet("plaza", 302, "Voided", 1, "Yes", coins=20, true_prob=0.90)
            self.assertEqual(ledger.update_settlement(302, "VOID", 0.0, source="plaza"), 1)
            analytics = ledger.get_analytics()
            self.assertEqual(analytics["void"], 1)
            self.assertEqual(analytics["won"], 3)
            self.assertEqual(analytics["lost"], 0)
            self.assertEqual(analytics["settled_bets"], 3)
            self.assertEqual(analytics["calibrated_samples"], 3)

            # Invalid status / NaN gain raise ValueError
            with self.assertRaises(ValueError):
                ledger.update_settlement(301, "PENDING", 5.0)
            with self.assertRaises(ValueError):
                ledger.update_settlement(301, "WON", math.nan)
            with self.assertRaises(ValueError):
                ledger.update_settlement(301, "WON", math.inf)

    def test_daily_stop_loss_and_daily_stake_cap_windowing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = BetLedger(db_path=Path(tmp) / "ledger.db")
            now_ts = int(time.time())
            yesterday_ts = now_ts - 86400 * 2

            # Yesterday's big loss (-100) and stake (100) must NOT trip today's daily stop-loss or daily stake cap
            ledger.record_bet("plaza", 1, "OldLoss", 1, "A", coins=100, created_at=yesterday_ts)
            ledger.update_settlement(1, "LOST", -100.0, source="plaza", settled_at=yesterday_ts)

            ok_today = ledger.check_risk_guardrails(
                proposed_coins=20,
                bankroll=500.0,
                max_daily_loss_coins=30.0,
                max_daily_coins=50,
                now_ts=now_ts,
            )
            self.assertTrue(ok_today["allowed"])

            # Today's realized loss (-35) trips max_daily_loss_coins=30
            ledger.record_bet("plaza", 2, "TodayLoss", 1, "A", coins=35, created_at=now_ts)
            ledger.update_settlement(2, "LOST", -35.0, source="plaza", settled_at=now_ts)

            blocked_loss = ledger.check_risk_guardrails(
                proposed_coins=10,
                bankroll=500.0,
                max_daily_loss_coins=30.0,
                now_ts=now_ts,
            )
            self.assertFalse(blocked_loss["allowed"])
            self.assertTrue(any("daily stop-loss" in r.lower() for r in blocked_loss["reasons"]))

            # Today's stake cap (35 staked + 20 proposed = 55 > 50)
            blocked_cap = ledger.check_risk_guardrails(
                proposed_coins=20,
                bankroll=500.0,
                max_daily_coins=50,
                now_ts=now_ts,
            )
            self.assertFalse(blocked_cap["allowed"])
            self.assertTrue(any("daily stake cap" in r.lower() for r in blocked_cap["reasons"]))

    def test_invalid_inputs_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = BetLedger(db_path=Path(tmp) / "ledger.db")
            with self.assertRaises(ValueError):
                ledger.record_bet("plaza", 1, "T", 1, "A", coins=0)
            with self.assertRaises(ValueError):
                ledger.record_bet("plaza", 1, "T", 1, "A", coins=-5)
            with self.assertRaises(ValueError):
                ledger.record_bet("plaza", 1, "T", 1, "A", coins=True)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                ledger.record_bet("plaza", 1, "T", 1, "A", coins=10, effective_odds=math.nan)
            with self.assertRaises(ValueError):
                ledger.export_records(Path(tmp) / "out.xml", fmt="xml")

            bad_guard = ledger.check_risk_guardrails(
                proposed_coins=10, bankroll=math.nan, max_exposure_pct=1.5
            )
            self.assertFalse(bad_guard["allowed"])


if __name__ == "__main__":
    unittest.main()
