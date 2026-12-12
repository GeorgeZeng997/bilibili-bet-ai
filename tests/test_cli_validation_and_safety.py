import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import cli
from bili_client import BiliClient
from ledger import BetLedger


class TestCLIValidationAndSafety(unittest.TestCase):
    def _run_cli(self, argv, fake_client=None, fake_ledger=None):
        parser = cli.build_parser()
        args = parser.parse_args(argv)
        buf = io.StringIO()
        patches = []
        if fake_client is not None:
            patches.append(mock.patch.object(cli, "BiliClient", return_value=fake_client))
        if fake_ledger is not None:
            patches.append(mock.patch.object(cli, "BetLedger", return_value=fake_ledger))

        with redirect_stdout(buf):
            if len(patches) == 2:
                with patches[0], patches[1]:
                    args.func(args)
            elif len(patches) == 1:
                with patches[0]:
                    args.func(args)
            else:
                args.func(args)
        return buf.getvalue()

    def test_cli_help_renders_cleanly_for_all_subcommands(self) -> None:
        parser = cli.build_parser()
        root_help = parser.format_help()
        self.assertIn("ROI %", root_help)
        for subcmd in ("login", "status", "analytics", "scan", "calc", "bet"):
            buf = io.StringIO()
            with redirect_stdout(buf), self.assertRaises(SystemExit) as ctx:
                parser.parse_args([subcmd, "--help"])
            self.assertEqual(ctx.exception.code, 0)
            self.assertIn("usage:", buf.getvalue())

    def test_parse_probs_arg_strict_validation(self) -> None:
        self.assertEqual(cli.parse_probs_arg("1:0.65, 2:0.35"), {1: 0.65, 2: 0.35})
        for bad in (
            "",
            "1:nan",
            "1:inf",
            "1:-0.1",
            "1:1.01",
            "1:abc",
            "not_a_pair",
            "1:0.5,garbage",
            "-1:0.5",
            "1:0.5,1:0.5",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                cli.parse_probs_arg(bad)

    def test_bet_defaults_to_dry_run_and_never_places_live_bet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = BiliClient(cookie_path=Path(tmp) / "cookies.json")
            client.save_cookies({"SESSDATA": "sess_tok", "bili_jct": "csrf_tok"})
            client.calc_plaza_award = lambda _p, _o, c: float(c) * 2.10  # type: ignore[assignment]
            client.place_plaza_bet = mock.MagicMock(side_effect=AssertionError("MUST NOT PLACE LIVE BET"))  # type: ignore[method-assign]
            ledger = BetLedger(db_path=Path(tmp) / "ledger.db")

            # Omitting --execute MUST run dry-run even when logged in
            out = self._run_cli(
                ["bet", "--source", "plaza", "--id", "555", "--opt", "1", "--coins", "10", "--bankroll", "500"],
                fake_client=client,
                fake_ledger=ledger,
            )
            self.assertIn("[DRY-RUN]", out)
            self.assertIn("--execute", out)
            client.place_plaza_bet.assert_not_called()
            self.assertEqual(ledger.get_summary()["total_bets"], 0)

            # Passing BOTH --execute and --dry-run -> --dry-run wins!
            out2 = self._run_cli(
                [
                    "bet",
                    "--source",
                    "plaza",
                    "--id",
                    "555",
                    "--opt",
                    "1",
                    "--coins",
                    "10",
                    "--bankroll",
                    "500",
                    "--execute",
                    "--dry-run",
                ],
                fake_client=client,
                fake_ledger=ledger,
            )
            self.assertIn("[DRY-RUN]", out2)
            client.place_plaza_bet.assert_not_called()
            self.assertEqual(ledger.get_summary()["total_bets"], 0)

    def test_live_bet_execute_reservation_idempotency_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = BiliClient(cookie_path=Path(tmp) / "cookies.json")
            client.save_cookies({"SESSDATA": "SECRET_SESS_99", "bili_jct": "SECRET_CSRF_99"})
            client.calc_plaza_award = lambda _p, _o, c: float(c) * 2.50  # type: ignore[assignment]
            client.place_plaza_bet = mock.MagicMock(return_value={"code": 0, "data": {"order_id": 1}})  # type: ignore[method-assign]
            ledger = BetLedger(db_path=Path(tmp) / "ledger.db")

            out = self._run_cli(
                [
                    "bet",
                    "--source",
                    "plaza",
                    "--id",
                    "700",
                    "--opt",
                    "2",
                    "--coins",
                    "20",
                    "--prob",
                    "0.60",
                    "--bankroll",
                    "500",
                    "--idempotency-key",
                    "live-key-700",
                    "--execute",
                ],
                fake_client=client,
                fake_ledger=ledger,
            )
            self.assertIn("Bet placed successfully", out)
            self.assertEqual(ledger.get_summary()["pending"], 1)
            self.assertEqual(ledger.get_summary()["pending_coins"], 20)
            client.place_plaza_bet.assert_called_once()

            # Re-running with same --idempotency-key is blocked BEFORE hitting API
            client.place_plaza_bet.reset_mock()
            with self.assertRaises(SystemExit) as ctx:
                self._run_cli(
                    [
                        "bet",
                        "--source",
                        "plaza",
                        "--id",
                        "700",
                        "--opt",
                        "2",
                        "--coins",
                        "20",
                        "--bankroll",
                        "500",
                        "--idempotency-key",
                        "live-key-700",
                        "--execute",
                    ],
                    fake_client=client,
                    fake_ledger=ledger,
                )
            self.assertEqual(ctx.exception.code, 1)
            client.place_plaza_bet.assert_not_called()

            # Remote API failure rolls back reservation and releases idempotency key
            client.place_plaza_bet = mock.MagicMock(return_value={"code": -400, "message": "failed"})  # type: ignore[method-assign]
            with self.assertRaises(SystemExit) as ctx2:
                self._run_cli(
                    [
                        "bet",
                        "--source",
                        "plaza",
                        "--id",
                        "701",
                        "--opt",
                        "1",
                        "--coins",
                        "10",
                        "--bankroll",
                        "500",
                        "--idempotency-key",
                        "fail-key-701",
                        "--execute",
                    ],
                    fake_client=client,
                    fake_ledger=ledger,
                )
            self.assertEqual(ctx2.exception.code, 1)
            self.assertFalse(ledger.has_idempotency_key("fail-key-701"))
            self.assertEqual(ledger.get_summary()["total_bets"], 1)

            # Remote API exception rolls back reservation and redacts secrets from stdout
            client.place_plaza_bet = mock.MagicMock(  # type: ignore[method-assign]
                side_effect=RuntimeError("network error SESSDATA=SECRET_SESS_99")
            )
            buf = io.StringIO()
            parser = cli.build_parser()
            args = parser.parse_args(
                [
                    "bet",
                    "--source",
                    "plaza",
                    "--id",
                    "702",
                    "--opt",
                    "1",
                    "--coins",
                    "10",
                    "--bankroll",
                    "500",
                    "--execute",
                ]
            )
            with (
                mock.patch.object(cli, "BiliClient", return_value=client),
                mock.patch.object(cli, "BetLedger", return_value=ledger),
                redirect_stdout(buf),
                self.assertRaises(SystemExit),
            ):
                args.func(args)
            err_out = buf.getvalue()
            self.assertNotIn("SECRET_SESS_99", err_out)
            self.assertEqual(ledger.get_summary()["total_bets"], 1)

    def test_cli_parameter_validation_rejects_invalid_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = BiliClient(cookie_path=Path(tmp) / "cookies.json")
            ledger = BetLedger(db_path=Path(tmp) / "ledger.db")

            invalid_invocations = [
                ["calc", "--id", "0", "--probs", "1:0.5"],
                ["calc", "--id", "1", "--probs", "1:nan"],
                ["calc", "--id", "1", "--probs", "1:0.5", "--kelly", "0"],
                ["calc", "--id", "1", "--probs", "1:0.5", "--kelly", "1.5"],
                ["calc", "--id", "1", "--probs", "1:0.5", "--max-bet", "0"],
                ["calc", "--id", "1", "--probs", "1:0.5", "--snipe-window", "-1"],
                ["bet", "--id", "0", "--coins", "10"],
                ["bet", "--id", "1", "--coins", "0"],
                ["bet", "--id", "1", "--coins", "250"],  # > default --max-single-bet 200
                ["bet", "--id", "1", "--coins", "10", "--prob", "1.5"],
                ["bet", "--id", "1", "--coins", "10", "--prob", "nan"],
                ["bet", "--id", "1", "--coins", "10", "--max-exposure-pct", "1.5"],
                ["bet", "--id", "1", "--coins", "10", "--max-daily-loss", "-5"],
                ["bet", "--id", "1", "--coins", "10", "--max-daily-coins", "-1"],
                ["bet", "--source", "esports", "--id", "1", "--qid", "2", "--detail-id", "3", "--coins", "11"],
                ["scan", "--max-hours", "-5"],
                ["status", "--limit", "0"],
            ]
            for argv in invalid_invocations:
                with self.assertRaises(SystemExit, msg=f"Should reject {argv}") as ctx:
                    self._run_cli(argv, fake_client=client, fake_ledger=ledger)
                self.assertEqual(ctx.exception.code, 1)

    def test_cli_login_cookie_validation_and_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = BiliClient(cookie_path=Path(tmp) / "cookies.json")
            client.get_nav_info = mock.MagicMock(  # type: ignore[method-assign]
                return_value={"code": 0, "data": {"isLogin": True, "uname": "Alice"}}
            )
            client.get_coin_balance = mock.MagicMock(return_value=123.5)  # type: ignore[method-assign]

            # Missing bili_jct rejected
            with self.assertRaises(SystemExit):
                self._run_cli(["login", "--cookie", "SESSDATA=only_sess"], fake_client=client)

            # --cookie-stdin reads securely without echoing raw tokens
            with mock.patch.object(cli.sys, "stdin", io.StringIO("SESSDATA=MY_SECRET_SESS; bili_jct=MY_SECRET_JCT")):
                out = self._run_cli(["login", "--cookie-stdin"], fake_client=client)
            self.assertIn("Alice", out)
            self.assertNotIn("MY_SECRET_SESS", out)
            self.assertNotIn("MY_SECRET_JCT", out)
            self.assertTrue(client.is_logged_in)

    def test_sync_plaza_settlements_handles_won_lost_void_and_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = BiliClient(cookie_path=Path(tmp) / "cookies.json")
            ledger = BetLedger(db_path=Path(tmp) / "ledger.db")
            ledger.record_bet("plaza", 10, "W", 1, "A", coins=10)
            ledger.record_bet("plaza", 11, "L", 1, "A", coins=10)
            ledger.record_bet("plaza", 12, "V", 1, "A", coins=10)

            client.get_plaza_mine_records = mock.MagicMock(  # type: ignore[method-assign]
                return_value={
                    "code": 0,
                    "data": {
                        "list": [
                            None,
                            {"predict_id": "bad"},
                            {"predict_id": 10, "show_status": 3, "total_profit": "15.5"},
                            {"predict_id": 11, "show_status": 3, "total_profit": -10},
                            {"predict_id": 12, "show_status": 3, "total_profit": 0},
                            {"predict_id": 13, "show_status": 1, "total_profit": 99},
                        ]
                    },
                }
            )
            updated = cli.sync_plaza_settlements(client, ledger, pages=1)
            self.assertEqual(updated, 3)
            summary = ledger.get_summary()
            self.assertEqual(summary["won"], 1)
            self.assertEqual(summary["lost"], 1)
            self.assertEqual(summary["void"], 1)
            self.assertAlmostEqual(summary["realized_pnl"], 5.5, places=2)


if __name__ == "__main__":
    unittest.main()
