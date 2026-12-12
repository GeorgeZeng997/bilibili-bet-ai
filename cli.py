import argparse
import dataclasses
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from auth import interactive_qr_login, parse_cookie_string
from bili_client import BiliClient, ESPORTS_MAX_COINS_PER_QUESTION, redact_secrets
from ledger import BetLedger
from quant import (
    evaluate_prediction_options,
    parse_hours_to_close,
    parse_pool_coins,
)

CATEGORY_MAP = {
    "all": (0, "All"),
    "game": (1, "Gaming"),
    "sport": (2, "Sports"),
    "ent": (3, "Entertainment"),
    "tech": (4, "Tech"),
    "acg": (5, "ACG"),
    "life": (6, "Lifestyle"),
    "other": (99, "Other"),
}


def _fail(message: str) -> None:
    print(f"Error: {message}")
    sys.exit(1)


def _validate_finite_float(
    value: float,
    name: str,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
    strict_min: bool = False,
) -> float:
    if not math.isfinite(value):
        _fail(f"{name} must be a finite number, got {value!r}.")
    if min_val is not None:
        if strict_min and value <= min_val:
            _fail(f"{name} must be > {min_val}, got {value}.")
        if not strict_min and value < min_val:
            _fail(f"{name} must be >= {min_val}, got {value}.")
    if max_val is not None and value > max_val:
        _fail(f"{name} must be <= {max_val}, got {value}.")
    return value


def parse_probs_arg(probs_raw: str) -> Dict[int, float]:
    """Parses and strictly validates `--probs '1:0.65,2:0.35'` arguments."""
    if not probs_raw or not probs_raw.strip():
        raise ValueError("no valid option probabilities provided. Expected format like --probs '1:0.65,2:0.35'.")

    true_probs: Dict[int, float] = {}
    for part in probs_raw.split(","):
        pair = part.strip()
        if not pair:
            continue
        if ":" not in pair:
            raise ValueError(f"malformed probability entry '{pair}'. Expected '<opt_idx>:<prob>' (e.g. '1:0.65').")
        k_str, v_str = pair.split(":", 1)
        try:
            opt_idx = int(k_str.strip())
        except ValueError as exc:
            raise ValueError(f"option index must be an integer, got '{k_str.strip()}' in '{pair}'.") from exc
        if opt_idx < 0:
            raise ValueError(f"option index must be >= 0, got {opt_idx} in '{pair}'.")
        try:
            prob_val = float(v_str.strip())
        except ValueError as exc:
            raise ValueError(f"probability must be numeric, got '{v_str.strip()}' in '{pair}'.") from exc
        if not math.isfinite(prob_val) or prob_val < 0.0 or prob_val > 1.0:
            raise ValueError(
                f"probability must be finite and within [0.0, 1.0], got '{pair}' (e.g. use 0.65 for 65%)."
            )
        if opt_idx in true_probs:
            raise ValueError(f"duplicate option index {opt_idx} in --probs.")
        true_probs[opt_idx] = prob_val

    if not true_probs:
        raise ValueError("no valid option probabilities parsed. Expected format like --probs '1:0.65,2:0.35'.")
    return true_probs


def cmd_login(args: argparse.Namespace) -> None:
    client = BiliClient()
    raw_cookie = args.cookie
    if not raw_cookie and getattr(args, "cookie_stdin", False):
        raw_cookie = sys.stdin.read().strip()
    if not raw_cookie and getattr(args, "cookie_env", False):
        raw_cookie = os.environ.get("BILIBET_COOKIE", "").strip()

    if raw_cookie:
        cookies = parse_cookie_string(raw_cookie)
        if not cookies or not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
            _fail("Cookie string must contain both SESSDATA and bili_jct tokens.")
        client.save_cookies(cookies)
        nav = client.get_nav_info()
        nav_data = nav.get("data") if isinstance(nav, dict) else None
        if nav.get("code") == 0 and isinstance(nav_data, dict) and nav_data.get("isLogin"):
            uname = nav_data.get("uname")
            coins = client.get_coin_balance()
            print(f"Cookie imported successfully! Account: {uname} | Coin balance: {coins}")
        else:
            print("Warning: Cookie saved, but login verification failed. Check SESSDATA and bili_jct.")
        return

    interactive_qr_login(client)


def sync_plaza_settlements(client: BiliClient, ledger: BetLedger, pages: int = 2) -> int:
    """Syncs settled Prediction Plaza records (`show_status == 3`) into local SQLite ledger."""
    updated = 0
    seen_ids = set()
    for page in range(1, max(1, int(pages)) + 1):
        res = client.get_plaza_mine_records(page=page, page_size=20)
        if not isinstance(res, dict) or res.get("code") != 0:
            break
        data = res.get("data")
        rec_list = data.get("list") if isinstance(data, dict) else None
        if not isinstance(rec_list, list) or not rec_list:
            break
        for r in rec_list:
            if not isinstance(r, dict):
                continue
            try:
                pid = int(r.get("predict_id") or 0)
            except (ValueError, TypeError):
                continue
            if pid <= 0 or pid in seen_ids:
                continue
            seen_ids.add(pid)
            try:
                show_status = int(r.get("show_status") or 0)
            except (ValueError, TypeError):
                continue
            if show_status == 3:
                try:
                    gain = float(r.get("total_profit") or 0.0)
                except (ValueError, TypeError):
                    gain = 0.0
                if not math.isfinite(gain):
                    gain = 0.0
                if gain > 0.0:
                    status = "WON"
                elif gain < 0.0:
                    status = "LOST"
                else:
                    status = "VOID"
                updated += ledger.update_settlement(pid, status, gain, source="plaza")
    return updated


def cmd_status(args: argparse.Namespace) -> None:
    if args.limit < 1:
        _fail("--limit must be >= 1.")
    client = BiliClient()
    ledger = BetLedger()
    print("=" * 75)
    print("BiliBet-AI - Account & Local Ledger Status")
    print("=" * 75)
    if client.is_logged_in:
        nav = client.get_nav_info()
        data = nav.get("data") if isinstance(nav, dict) else None
        if isinstance(data, dict) and data.get("isLogin"):
            coins = client.get_coin_balance()
            print(f"Login Status : Logged in ({data.get('uname')}, UID: {data.get('mid')})")
            print(f"Coin Balance : {coins:.1f} coins")
            try:
                ov = client.get_plaza_mine_overview()
                if isinstance(ov, dict) and ov.get("code") == 0 and isinstance(ov.get("data"), dict):
                    od = ov["data"]
                    print(
                        f"Plaza Summary: Available {od.get('balance')} coins | "
                        f"6M Net Profit {od.get('half_year_profit')} coins | Accuracy {od.get('accuracy')}%"
                    )
            except Exception:
                pass

            if not args.no_sync:
                try:
                    sync_plaza_settlements(client, ledger)
                except Exception:
                    pass
        else:
            print("Login Status : Local cookies expired. Run `python cli.py login` to re-authenticate.")
    else:
        print(
            "Login Status : Not logged in (market scanning & odds calc work without login; run `python cli.py login` before betting)."
        )

    summary = ledger.get_summary()
    if summary["total_bets"] > 0:
        void_part = f" | Void {summary['void']}" if summary.get("void", 0) > 0 else ""
        print(
            f"Local Ledger : {summary['total_bets']} total | "
            f"Won {summary['won']} | Lost {summary['lost']}{void_part} | "
            f"Pending {summary['pending']} ({summary['pending_coins']} coins) | "
            f"Realized PnL {summary['realized_pnl']:+.1f} coins"
        )

    if args.export:
        out = Path(args.export)
        exported = ledger.export_records(out)
        print(f"Exported {exported} ledger record(s) to {out}")

    bets = ledger.list_bets(limit=args.limit)
    print(f"\nRecent Local Bets (latest {len(bets)}):")
    if not bets:
        print("  No local bets recorded yet.")
    else:
        for b in bets:
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(b["created_at"]))
            st = b.get("status", "PENDING")
            if st == "WON":
                badge = f"WON {b.get('actual_gain', 0.0):+.1f}"
            elif st == "LOST":
                badge = f"LOST {b.get('actual_gain', 0.0):+.1f}"
            elif st == "VOID":
                badge = f"VOID {b.get('actual_gain', 0.0):+.1f}"
            else:
                badge = st
            print(
                f"  [{ts}] [{badge}] [{b['source']}#{b['predict_id']}] {b['title']} -> "
                f"[{b['opt_desc']}] {b['coins']} coins (entry odds: {b['effective_odds']:.2f}x, EV: {b['ev_ratio']*100:+.1f}%)"
            )


def cmd_analytics(args: argparse.Namespace) -> None:
    client = BiliClient()
    ledger = BetLedger()
    if client.is_logged_in and not args.no_sync:
        try:
            sync_plaza_settlements(client, ledger)
        except Exception:
            pass

    metrics = ledger.get_analytics()
    pf = metrics["profit_factor"]
    if pf is not None and math.isinf(pf):
        metrics_json = dict(metrics, profit_factor="INF")
    else:
        metrics_json = dict(metrics)

    if args.export:
        out = Path(args.export)
        exported = ledger.export_records(out)
        metrics_json["exported_rows"] = exported
        metrics_json["export_path"] = str(out)

    if args.json:
        print(json.dumps(metrics_json, ensure_ascii=False, indent=2))
        return

    print("=" * 78)
    print("BiliBet-AI - Quantitative Portfolio Analytics")
    print("=" * 78)
    print(
        f"Total Bets     : {metrics['total_bets']} "
        f"(Settled: {metrics['settled_bets']} | Won: {metrics['won']} | Lost: {metrics['lost']} | "
        f"Void: {metrics.get('void', 0)} | Pending: {metrics['pending']} [{metrics['pending_coins']} coins])"
    )
    print(f"Settled Stake  : {metrics['settled_staked_coins']} coins")
    print(
        f"Realized PnL   : {metrics['realized_pnl']:+.2f} coins "
        f"(Gross Profit: +{metrics['gross_profit']:.2f} | Gross Loss: -{metrics['gross_loss']:.2f})"
    )
    pf_str = "N/A" if pf is None else ("INF (0 losses)" if math.isinf(pf) else f"{pf:.2f}")
    brier_str = (
        f"{metrics['brier_score']:.4f} (n={metrics['calibrated_samples']}, lower is better)"
        if metrics["brier_score"] is not None
        else "N/A (no settled bets with recorded --prob)"
    )
    print(f"Win Rate & ROI : {metrics['win_rate_pct']:.1f}% Win Rate | {metrics['roi_pct']:+.2f}% Settled ROI")
    print(f"Profit Factor  : {pf_str}")
    print(
        f"Drawdown       : Max {metrics['max_drawdown_coins']:.2f} coins | "
        f"Current {metrics['current_drawdown_coins']:.2f} coins"
    )
    print(f"Brier Score    : {brier_str}")
    if metrics["by_source"]:
        print("\nChannel Breakdown:")
        for src, bucket in sorted(metrics["by_source"].items()):
            print(
                f"  - {src:<8}: {bucket['bets']} bets ({bucket['settled']} settled), "
                f"staked {bucket['staked_coins']} coins, PnL {bucket['realized_pnl']:+.2f} coins"
            )
    if args.export:
        print(f"\nExported {metrics_json['exported_rows']} ledger record(s) to {metrics_json['export_path']}")


def cmd_scan(args: argparse.Namespace) -> None:
    _validate_finite_float(args.max_hours, "--max-hours", min_val=0.0)
    client = BiliClient()
    categories_to_scan: List[str] = []
    if args.category == "by-tab":
        categories_to_scan = ["game", "sport", "ent", "tech", "acg", "life", "other"]
    else:
        categories_to_scan = [args.category]

    all_plaza_items: Dict[int, Dict[str, Any]] = {}
    for cat_key in categories_to_scan:
        cid, cname = CATEGORY_MAP[cat_key]
        predicts, _ = client.get_plaza_all_items(
            classify_id=cid,
            state_filter=1,
            order_type=0,
            expand_groups=not args.no_expand,
        )
        for p in predicts:
            pid = p["id"]
            if pid not in all_plaza_items:
                p["_category"] = cname
                all_plaza_items[pid] = p
            elif p.get("_category") == "All" and cname != "All":
                all_plaza_items[pid]["_category"] = cname

    plaza_list = list(all_plaza_items.values())
    for p in plaza_list:
        disp = p.get("display_text", "")
        p["_pool_coins"] = parse_pool_coins(disp)
        p["_hours_to_close"] = parse_hours_to_close(disp)

    if args.max_hours > 0:
        plaza_list = [
            p
            for p in plaza_list
            if p.get("_hours_to_close") is not None and p["_hours_to_close"] <= args.max_hours
        ]

    if args.with_odds:
        for p in plaza_list:
            pid = p["id"]
            for opt in p.get("options") or []:
                pred10 = client.calc_plaza_award(pid, int(opt["opt_idx"]), 10)
                opt["effective_odds_10"] = round(pred10 / 10.0, 3) if pred10 > 0 else 0.0
                opt["predicted_10"] = pred10

    esports_list: List[Dict[str, Any]] = []
    if args.include_esports:
        raw_esports = client.get_esports_questions()
        for item in raw_esports:
            if not isinstance(item, dict):
                continue
            contest = item.get("contest") or {}
            season = contest.get("season") or {}
            for q in item.get("questions") or []:
                if not isinstance(q, dict):
                    continue
                esports_list.append(
                    {
                        "contest_id": contest.get("id"),
                        "question_id": q.get("id"),
                        "season": season.get("title", ""),
                        "stage": contest.get("game_stage", ""),
                        "start_time": contest.get("stime", 0),
                        "title": q.get("title", ""),
                        "is_guess": q.get("is_guess", 0),
                        "options": [
                            {
                                "detail_id": d.get("detail_id"),
                                "option": d.get("option"),
                                "odds": d.get("odds"),
                            }
                            for d in (q.get("details") or [])
                            if isinstance(d, dict)
                        ],
                    }
                )

    if args.json:
        print(
            json.dumps(
                {"plaza": plaza_list, "esports": esports_list},
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    print("=" * 85)
    print(f"[Prediction Plaza] Found {len(plaza_list)} active market(s)")
    print("=" * 85)
    for p in plaza_list:
        cat = p.get("_category", "All")
        grp = f" [Topic:{p['_group_title']}]" if p.get("_group_title") else ""
        hrs = p.get("_hours_to_close")
        hrs_tag = f" | ~{hrs:.1f}h to close" if hrs is not None else ""
        print(f"\n[#{p['id']}] [{cat}]{grp} {p['title']}")
        print(f"   Pool / Status: {p.get('display_text', '')}{hrs_tag}")
        for opt in p.get("options") or []:
            odds_str = (
                f" | 10-coin snapshot odds: {opt['effective_odds_10']:.2f}x (returns {opt['predicted_10']})"
                if "effective_odds_10" in opt
                else ""
            )
            print(f"   - Option {opt['opt_idx']}: {opt['opt_desc']} (crowd: {opt.get('percent', 0)}%{odds_str})")

    if esports_list:
        print("\n" + "=" * 85)
        print(f"[Esports Match Center (/x/esports/guess)] Found {len(esports_list)} active market(s)")
        print("=" * 85)
        for eq in esports_list:
            start_str = time.strftime("%m-%d %H:%M", time.localtime(eq["start_time"])) if eq["start_time"] else ""
            opts_str = " vs ".join(
                f"{o['option']} (odds:{o['odds']}x, detail_id:{o['detail_id']})" for o in eq["options"]
            )
            print(
                f"[cid={eq['contest_id']} qid={eq['question_id']}] [{eq['season']} {start_str}] {eq['title']} -> {opts_str}"
            )


def cmd_calc(args: argparse.Namespace) -> None:
    if args.id <= 0:
        _fail("--id must be a positive integer.")
    _validate_finite_float(args.bankroll, "--bankroll", min_val=0.0)
    _validate_finite_float(args.kelly, "--kelly", min_val=0.0, max_val=1.0, strict_min=True)
    if args.max_bet < 1:
        _fail("--max-bet must be >= 1.")
    _validate_finite_float(args.pool_coins, "--pool-coins", min_val=0.0)
    _validate_finite_float(args.hours_to_close, "--hours-to-close")
    _validate_finite_float(args.snipe_window, "--snipe-window", min_val=0.0)

    try:
        true_probs = parse_probs_arg(args.probs)
    except ValueError as exc:
        _fail(str(exc))

    client = BiliClient()
    bankroll = args.bankroll
    if bankroll <= 0 and client.is_logged_in:
        bankroll = client.get_coin_balance()
    if bankroll <= 0:
        bankroll = 500.0

    title = args.title or ""
    pool_coins = args.pool_coins
    hours_to_close: Optional[float] = args.hours_to_close if args.hours_to_close >= 0 else None
    options: List[Dict[str, Any]] = []

    # Automatically enrich metadata (title, options, pool_coins, close_time) from /predict/detail
    try:
        dres = client.get_plaza_detail(args.id)
        ddata = dres.get("data") if isinstance(dres, dict) else None
        if dres.get("code") == 0 and isinstance(ddata, dict):
            if not title and ddata.get("title"):
                title = str(ddata["title"])
            if pool_coins <= 0 and ddata.get("total_coin") is not None:
                pool_coins = parse_pool_coins(str(ddata["total_coin"]))
            if hours_to_close is None and ddata.get("close_time"):
                hours_to_close = parse_hours_to_close(str(ddata["close_time"]))
            if isinstance(ddata.get("options"), list):
                options = [
                    {
                        "opt_idx": int(o["opt_idx"]),
                        "opt_desc": o.get("opt_desc", f"Option {o['opt_idx']}"),
                        "percent": float(o.get("percent") or 0.0),
                    }
                    for o in ddata["options"]
                    if isinstance(o, dict) and "opt_idx" in o and int(o["opt_idx"]) in true_probs
                ]
    except Exception:
        pass

    if not options:
        options = [{"opt_idx": k, "opt_desc": f"Option {k}", "percent": 0.0} for k in sorted(true_probs.keys())]
    if not title:
        title = f"Prediction Plaza #{args.id}"

    analyses = evaluate_prediction_options(
        predict_id=args.id,
        options=options,
        true_probs=true_probs,
        calc_fn=client.calc_plaza_award,
        bankroll=bankroll,
        kelly_fraction=args.kelly,
        max_single_bet=args.max_bet,
        pool_coins=pool_coins,
        hours_to_close=hours_to_close,
        ignore_drift=args.ignore_drift,
        snipe_window_hours=args.snipe_window,
    )

    if args.json:
        print(
            json.dumps(
                {
                    "predict_id": args.id,
                    "title": title,
                    "bankroll": bankroll,
                    "pool_coins": pool_coins,
                    "hours_to_close": hours_to_close,
                    "analyses": [dataclasses.asdict(a) for a in analyses],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    pool_desc = f"{pool_coins:.0f} coins" if pool_coins > 0 else "Unknown"
    hrs_desc = f"{hours_to_close:.1f}h" if hours_to_close is not None else "Unknown"

    print("=" * 84)
    print(f"[+EV & Parimutuel Drift Analysis] {title} (ID: #{args.id})")
    print(
        f"Bankroll: {bankroll:.1f} | Kelly Fraction: {args.kelly:.2f} | Max Bet: {args.max_bet} | "
        f"Pool: {pool_desc} | Closes In: {hrs_desc} | Snipe Window: <={args.snipe_window:.0f}h"
    )
    print("=" * 84)
    for a in analyses:
        print(
            f"Option {a.opt_idx} [{a.opt_desc}] (Crowd share: {a.crowd_percent:.0f}%):\n"
            f"  - Objective Win Prob (p_true) : {a.true_prob*100:.1f}%\n"
            f"  - 10-Coin Snapshot Odds       : {a.effective_odds_10:.2f}x (Snapshot EV: {a.ev_ratio*100:+.1f}%)\n"
            f"  - Drift-Discounted Odds       : {a.terminal_odds_10:.2f}x (Retention: {a.drift_retention*100:.0f}%, "
            f"Conservative EV: {a.conservative_ev_ratio*100:+.1f}%, Edge: {a.edge_pp:+.1f} pp)\n"
            f"  - Tier                        : [{a.tier}] {a.note}\n"
            f"  - Recommended Kelly Stake     : {a.recommended_coins} coins "
            f"(Est. Return: {a.expected_return_coins:.1f} coins, Eff. Odds: {a.effective_odds_at_rec:.2f}x, "
            f"Expected Net Profit: {a.expected_net_profit:+.2f} coins)"
        )


def cmd_bet(args: argparse.Namespace) -> None:
    if args.id <= 0:
        _fail("--id must be a positive integer.")
    if args.coins <= 0:
        _fail("bet amount (--coins) must be greater than 0.")
    if args.max_single_bet < 0:
        _fail("--max-single-bet must be >= 0.")
    if args.max_single_bet > 0 and args.coins > args.max_single_bet:
        _fail(
            f"bet amount ({args.coins} coins) exceeds --max-single-bet cap ({args.max_single_bet} coins)."
        )

    _validate_finite_float(args.prob, "--prob", min_val=0.0, max_val=1.0)
    _validate_finite_float(args.odds, "--odds", min_val=0.0)
    _validate_finite_float(args.bankroll, "--bankroll", min_val=0.0)
    _validate_finite_float(args.max_exposure_pct, "--max-exposure-pct", min_val=0.0, max_val=1.0)
    _validate_finite_float(args.max_drawdown, "--max-drawdown", min_val=0.0)
    _validate_finite_float(args.max_daily_loss, "--max-daily-loss", min_val=0.0)
    if args.max_daily_coins < 0:
        _fail("--max-daily-coins must be >= 0.")

    # Safe-by-default: dry-run unless --execute is explicitly passed (and --dry-run always wins)
    is_dry_run = bool(args.dry_run or not args.execute)

    if args.source == "plaza":
        if args.opt < 0:
            _fail("--opt must be >= 0 for Prediction Plaza bets.")
    elif args.source == "esports":
        if args.qid <= 0 or args.detail_id <= 0:
            _fail("esports bet requires positive --id (contest_id), --qid (question_id), and --detail-id (detail_id).")
        if args.coins > ESPORTS_MAX_COINS_PER_QUESTION:
            _fail(
                f"Esports Match Center (/x/esports/guess/add) caps each question at {ESPORTS_MAX_COINS_PER_QUESTION} coins; "
                f"got --coins={args.coins} (exceeding triggers code=75204)."
            )

    client = BiliClient()
    ledger = BetLedger()
    if not is_dry_run and not client.is_logged_in:
        _fail("Not logged into Bilibili! Run `python cli.py login` first (or omit --execute for dry-run simulation).")

    bankroll = args.bankroll
    if bankroll <= 0.0 and client.is_logged_in:
        try:
            bankroll = client.get_coin_balance()
        except Exception:
            bankroll = 0.0

    target_pid = args.id if args.source == "plaza" else args.qid
    idem_key = args.idempotency_key.strip() or None
    mode_hint = (
        ""
        if args.dry_run
        else " | Default dry-run safety active: pass --execute to place a real bet"
    )

    if is_dry_run:
        risk_check = ledger.check_risk_guardrails(
            proposed_coins=args.coins,
            bankroll=bankroll,
            max_exposure_pct=args.max_exposure_pct,
            max_drawdown_coins=args.max_drawdown,
            max_daily_loss_coins=args.max_daily_loss,
            max_daily_coins=args.max_daily_coins,
            source=args.source,
            predict_id=target_pid,
            prevent_duplicate_pending=args.no_duplicate,
            idempotency_key=idem_key,
        )
        if not risk_check["allowed"]:
            print("Risk Guardrail Blocked Execution:")
            for reason in risk_check["reasons"]:
                print(f"  - {reason}")
            sys.exit(1)

        if args.source == "plaza":
            est = client.calc_plaza_award(args.id, args.opt, args.coins)
            eff_odds = est / float(args.coins) if est > 0 and args.coins > 0 else 0.0
            ev_ratio = (args.prob * eff_odds - 1.0) if args.prob > 0 and eff_odds > 0 else 0.0
            print(
                f"[DRY-RUN] Simulated [Prediction Plaza #{args.id}] Option {args.opt} | Stake: {args.coins} coins | "
                f"Snapshot Return: {est:.1f} coins ({eff_odds:.2f}x) | EV: {ev_ratio*100:+.1f}% | "
                f"Projected Exposure: {risk_check['projected_exposure_pct']:.1f}% "
                f"(No API mutation or ledger write{mode_hint})."
            )
            return

        ev_ratio = (args.prob * args.odds - 1.0) if args.prob > 0 and args.odds > 0 else 0.0
        print(
            f"[DRY-RUN] Simulated [Esports cid={args.id} qid={args.qid}] detail_id={args.detail_id} | "
            f"Stake: {args.coins} coins | Odds: {args.odds:.2f}x | EV: {ev_ratio*100:+.1f}% | "
            f"Projected Exposure: {risk_check['projected_exposure_pct']:.1f}% "
            f"(No API mutation or ledger write{mode_hint})."
        )
        return

    # Live execution path (--execute without --dry-run):
    # Probe snapshot odds first (plaza), then atomically check guardrails + reserve ledger slot
    if args.source == "plaza":
        est = client.calc_plaza_award(args.id, args.opt, args.coins)
        eff_odds = est / float(args.coins) if est > 0 and args.coins > 0 else 0.0
        ev_ratio = (args.prob * eff_odds - 1.0) if args.prob > 0 and eff_odds > 0 else 0.0
        bet_title = args.title or f"Plaza#{args.id}"
        bet_opt_idx = args.opt
        bet_opt_desc = args.opt_desc or f"Option {args.opt}"
        expected_return = est
    else:
        eff_odds = args.odds
        ev_ratio = (args.prob * args.odds - 1.0) if args.prob > 0 and args.odds > 0 else 0.0
        bet_title = args.title or f"Esports#{args.id}_Q{args.qid}"
        bet_opt_idx = args.detail_id
        bet_opt_desc = args.opt_desc or str(args.detail_id)
        expected_return = args.coins * args.odds

    reservation = ledger.reserve_bet_with_guardrails(
        source=args.source,
        predict_id=target_pid,
        title=bet_title,
        opt_idx=bet_opt_idx,
        opt_desc=bet_opt_desc,
        coins=args.coins,
        effective_odds=eff_odds,
        true_prob=args.prob,
        ev_ratio=ev_ratio,
        expected_return=expected_return,
        reason=args.reason,
        bankroll=bankroll,
        max_exposure_pct=args.max_exposure_pct,
        max_drawdown_coins=args.max_drawdown,
        max_daily_loss_coins=args.max_daily_loss,
        max_daily_coins=args.max_daily_coins,
        prevent_duplicate_pending=args.no_duplicate,
        idempotency_key=idem_key,
    )
    if not reservation["allowed"]:
        print("Risk Guardrail Blocked Execution:")
        for reason in reservation["reasons"]:
            print(f"  - {reason}")
        sys.exit(1)

    bet_id = int(reservation["bet_id"])
    try:
        if args.source == "plaza":
            print(
                f"Placing bet on [Prediction Plaza #{args.id}] Option {args.opt} with {args.coins} coins "
                f"(snapshot est. return {expected_return:.1f} coins, {eff_odds:.2f}x)..."
            )
            res = client.place_plaza_bet(predict_id=args.id, opt_idx=args.opt, coins=args.coins)
        else:
            print(
                f"Placing bet on [Esports cid={args.id} qid={args.qid}] detail_id={args.detail_id} "
                f"with {args.coins} coins..."
            )
            res = client.place_esports_bet(
                contest_id=args.id,
                question_id=args.qid,
                detail_id=args.detail_id,
                coins=args.coins,
            )
    except Exception as exc:
        ledger.cancel_reserved_bet(bet_id)
        _fail(f"Bet request aborted and reservation released: {redact_secrets(str(exc))}")

    if isinstance(res, dict) and res.get("code") == 0:
        ledger.confirm_reserved_bet(bet_id)
        if args.source == "plaza":
            print("Bet placed successfully! Response:", json.dumps(res.get("data", {}), ensure_ascii=False))
        else:
            print("Esports bet placed successfully!")
    else:
        ledger.cancel_reserved_bet(bet_id)
        code = res.get("code") if isinstance(res, dict) else "unknown"
        msg = redact_secrets(str(res.get("message"))) if isinstance(res, dict) else "malformed response"
        if args.source == "plaza":
            print(f"Bet failed (code={code}): {msg}")
        else:
            print(f"Esports bet failed (code={code}): {msg}")
        sys.exit(1)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="BiliBet-AI: Parimutuel +EV Scanner & Fractional Kelly CLI for Bilibili Prediction Markets"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="Authenticate via QR code or browser Cookie string")
    p_login.add_argument("--cookie", type=str, default="", help="Paste raw browser Cookie header string directly")
    p_login.add_argument("--cookie-stdin", action="store_true", help="Read raw Cookie header string from stdin (avoids shell history)")
    p_login.add_argument("--cookie-env", action="store_true", help="Read raw Cookie header string from BILIBET_COOKIE environment variable")
    p_login.set_defaults(func=cmd_login)

    p_status = sub.add_parser("status", help="Show account coin balance, auto-sync settled PnL, and view local ledger")
    p_status.add_argument("--no-sync", action="store_true", help="Skip syncing settled outcomes from /predict/mine/records")
    p_status.add_argument("--limit", type=int, default=15, help="Number of recent local ledger bets to display")
    p_status.add_argument("--export", type=str, default="", help="Optional path to export ledger (.csv or .json)")
    p_status.set_defaults(func=cmd_status)

    p_analytics = sub.add_parser(
        "analytics",
        help="Compute portfolio ROI %%, Profit Factor, Max Drawdown, Brier calibration score, and export CSV/JSON",
    )
    p_analytics.add_argument("--no-sync", action="store_true", help="Skip syncing settled outcomes before computing analytics")
    p_analytics.add_argument("--export", type=str, default="", help="Export full ledger history to .csv or .json")
    p_analytics.add_argument("--json", action="store_true", help="Output analytics summary as JSON")
    p_analytics.set_defaults(func=cmd_analytics)

    p_scan = sub.add_parser("scan", help="Scan active Prediction Plaza categories and Esports Match Center markets")
    p_scan.add_argument(
        "--category",
        choices=["all", "by-tab", "game", "sport", "ent", "tech", "acg", "life", "other"],
        default="by-tab",
        help="Category filter (by-tab scans all categories and tags each item)",
    )
    p_scan.add_argument("--no-expand", action="store_true", help="Do not expand nested topic groups")
    p_scan.add_argument("--max-hours", type=float, default=0.0, help="Only show markets closing within <= N hours")
    p_scan.add_argument("--with-odds", action="store_true", help="Probe live 10-coin snapshot odds via /predict/calc")
    p_scan.add_argument("--include-esports", action="store_true", help="Also scan Esports Match Center (/x/esports/guess)")
    p_scan.add_argument("--json", action="store_true", help="Output results as JSON")
    p_scan.set_defaults(func=cmd_scan)

    p_calc = sub.add_parser(
        "calc", help="Run parimutuel odds-drift discounting, snipe-window check, and Fractional Kelly sizing"
    )
    p_calc.add_argument("--id", type=int, required=True, help="Prediction Plaza predict_id")
    p_calc.add_argument("--probs", type=str, required=True, help="Estimated true probabilities, e.g. '1:0.65,2:0.35'")
    p_calc.add_argument("--title", type=str, default="", help="Optional market title override")
    p_calc.add_argument("--bankroll", type=float, default=0.0, help="Coin bankroll for Kelly sizing (defaults to live balance or 500)")
    p_calc.add_argument("--kelly", type=float, default=0.25, help="Fractional Kelly multiplier (default: 0.25 Quarter-Kelly)")
    p_calc.add_argument("--max-bet", type=int, default=100, help="Maximum single-bet coin cap")
    p_calc.add_argument("--pool-coins", type=float, default=0.0, help="Override current pool coins (auto-fetched by default)")
    p_calc.add_argument("--hours-to-close", type=float, default=-1.0, help="Override hours to close (auto-fetched by default)")
    p_calc.add_argument(
        "--snipe-window", type=float, default=24.0, help="Maximum hours to close allowed before flagging SNIPE_LATER (default: 24h)"
    )
    p_calc.add_argument("--ignore-drift", action="store_true", help="Disable odds-drift discounting and snipe-window guard")
    p_calc.add_argument("--json", action="store_true", help="Output Kelly analysis as JSON")
    p_calc.set_defaults(func=cmd_calc)

    p_bet = sub.add_parser(
        "bet",
        help="Simulate (default dry-run) or --execute a coin bet with portfolio risk guardrails",
    )
    p_bet.add_argument("--source", choices=["plaza", "esports"], default="plaza", help="Market channel")
    p_bet.add_argument("--id", type=int, required=True, help="predict_id for plaza, or contest_id for esports")
    p_bet.add_argument("--opt", type=int, default=1, help="Option index opt_idx for plaza (e.g. 1, 2)")
    p_bet.add_argument("--qid", type=int, default=0, help="question_id for esports")
    p_bet.add_argument("--detail-id", type=int, default=0, help="detail_id for esports")
    p_bet.add_argument("--coins", type=int, required=True, help="Coins to wager (esports max: 10 per question)")
    p_bet.add_argument("--title", type=str, default="", help="Market title for ledger record")
    p_bet.add_argument("--opt-desc", type=str, default="", help="Option label for ledger record")
    p_bet.add_argument("--prob", type=float, default=0.0, help="Estimated true win probability")
    p_bet.add_argument("--odds", type=float, default=0.0, help="Decimal odds for esports")
    p_bet.add_argument("--reason", type=str, default="", help="Rationale note for ledger record")
    p_bet.add_argument(
        "--dry-run",
        action="store_true",
        help="Force dry-run simulation (overrides --execute; dry-run is also the safe default)",
    )
    p_bet.add_argument(
        "--execute",
        action="store_true",
        help="Explicitly authorize placing a real coin bet on Bilibili (required for live execution)",
    )
    p_bet.add_argument("--bankroll", type=float, default=0.0, help="Override bankroll for exposure guardrail check")
    p_bet.add_argument(
        "--max-single-bet",
        type=int,
        default=200,
        help="Local single-bet coin cap to prevent fat-finger stakes (default: 200; set 0 to disable)",
    )
    p_bet.add_argument(
        "--max-exposure-pct",
        type=float,
        default=0.35,
        help="Max fraction of total equity allowed in active PENDING bets (default: 0.35; set 0 to disable)",
    )
    p_bet.add_argument(
        "--max-drawdown",
        type=float,
        default=0.0,
        help="Drawdown circuit breaker in coins (blocks new bets when current drawdown >= limit; 0 disables)",
    )
    p_bet.add_argument(
        "--max-daily-loss",
        type=float,
        default=0.0,
        help="Daily stop-loss circuit breaker in coins (blocks new bets when today's realized loss >= limit; 0 disables)",
    )
    p_bet.add_argument(
        "--max-daily-coins",
        type=int,
        default=0,
        help="Maximum total coins allowed to be staked per local calendar day (0 disables)",
    )
    p_bet.add_argument(
        "--idempotency-key",
        type=str,
        default="",
        help="Optional unique client key to guarantee at-most-once bet execution across retries",
    )
    p_bet.add_argument(
        "--no-duplicate",
        action="store_true",
        help="Block execution if a PENDING bet already exists for the same market",
    )
    p_bet.set_defaults(func=cmd_bet)
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
