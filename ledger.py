import contextlib
import csv
import datetime
import json
import math
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

VALID_SETTLEMENT_STATUSES = ("WON", "LOST", "VOID")
ACTIVE_EXPOSURE_STATUSES = ("PENDING", "RESERVED")


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        val = float(value)
    except (ValueError, TypeError):
        return default
    return val if math.isfinite(val) else default


def _require_finite_float(value: Any, name: str) -> float:
    try:
        val = float(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(val):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return val


def _require_positive_coins(coins: Any) -> int:
    if isinstance(coins, bool) or not isinstance(coins, int) or coins <= 0:
        raise ValueError(f"coins must be a positive integer, got {coins!r}")
    return coins


def _normalize_idempotency_key(key: Optional[str]) -> Optional[str]:
    if key is None:
        return None
    cleaned = str(key).strip()
    if not cleaned:
        return None
    if len(cleaned) > 128:
        raise ValueError("idempotency_key must be at most 128 characters")
    return cleaned


class BetLedger:
    def __init__(self, db_path: Optional[Path] = None, busy_timeout_ms: int = 15000):
        self.db_path = db_path or (Path(__file__).parent / "data" / "ledger.db")
        self.busy_timeout_ms = max(1000, int(busy_timeout_ms))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            self.db_path,
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        try:
            conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms};")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS bets (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        created_at INTEGER NOT NULL,
                        source TEXT NOT NULL,
                        predict_id INTEGER NOT NULL,
                        title TEXT NOT NULL,
                        category TEXT DEFAULT '',
                        opt_idx INTEGER NOT NULL,
                        opt_desc TEXT NOT NULL,
                        coins INTEGER NOT NULL CHECK (coins > 0),
                        effective_odds REAL DEFAULT 0.0,
                        true_prob REAL DEFAULT 0.0,
                        ev_ratio REAL DEFAULT 0.0,
                        expected_return REAL DEFAULT 0.0,
                        reason TEXT DEFAULT '',
                        status TEXT DEFAULT 'PENDING',
                        actual_gain REAL DEFAULT 0.0,
                        idempotency_key TEXT,
                        settled_at INTEGER
                    )
                    """
                )
                cols = {row[1] for row in conn.execute("PRAGMA table_info(bets)").fetchall()}
                if "idempotency_key" not in cols:
                    conn.execute("ALTER TABLE bets ADD COLUMN idempotency_key TEXT;")
                if "settled_at" not in cols:
                    conn.execute("ALTER TABLE bets ADD COLUMN settled_at INTEGER;")

                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_bets_idempotency_key
                    ON bets(idempotency_key)
                    WHERE idempotency_key IS NOT NULL
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_bets_source_pid_status
                    ON bets(source, predict_id, status)
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_bets_created_at
                    ON bets(created_at)
                    """
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def has_idempotency_key(self, idempotency_key: str) -> bool:
        key = _normalize_idempotency_key(idempotency_key)
        if not key:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM bets WHERE idempotency_key = ? LIMIT 1",
                (key,),
            ).fetchone()
            return row is not None

    def get_bet_by_idempotency_key(self, idempotency_key: str) -> Optional[Dict[str, Any]]:
        key = _normalize_idempotency_key(idempotency_key)
        if not key:
            return None
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM bets WHERE idempotency_key = ? LIMIT 1",
                (key,),
            ).fetchone()
            return dict(row) if row is not None else None

    def record_bet(
        self,
        source: str,
        predict_id: int,
        title: str,
        opt_idx: int,
        opt_desc: str,
        coins: int,
        effective_odds: float = 0.0,
        true_prob: float = 0.0,
        ev_ratio: float = 0.0,
        expected_return: float = 0.0,
        category: str = "",
        reason: str = "",
        idempotency_key: Optional[str] = None,
        created_at: Optional[int] = None,
    ) -> int:
        valid_coins = _require_positive_coins(coins)
        eff_odds = _require_finite_float(effective_odds, "effective_odds")
        t_prob = _require_finite_float(true_prob, "true_prob")
        ev = _require_finite_float(ev_ratio, "ev_ratio")
        exp_ret = _require_finite_float(expected_return, "expected_return")
        idem_key = _normalize_idempotency_key(idempotency_key)
        ts = int(created_at) if created_at is not None else int(time.time())

        with self._transaction() as conn:
            if idem_key is not None:
                existing = conn.execute(
                    "SELECT id FROM bets WHERE idempotency_key = ? LIMIT 1",
                    (idem_key,),
                ).fetchone()
                if existing is not None:
                    return int(existing[0])

            cur = conn.execute(
                """
                INSERT INTO bets (
                    created_at, source, predict_id, title, category,
                    opt_idx, opt_desc, coins, effective_odds, true_prob,
                    ev_ratio, expected_return, reason, idempotency_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    str(source),
                    int(predict_id),
                    str(title),
                    str(category),
                    int(opt_idx),
                    str(opt_desc),
                    valid_coins,
                    eff_odds,
                    t_prob,
                    ev,
                    exp_ret,
                    str(reason),
                    idem_key,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_bets(self, limit: int = 50) -> List[Dict[str, Any]]:
        safe_limit = max(1, int(limit))
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM bets ORDER BY created_at DESC, id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def has_pending_bet(self, source: str, predict_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM bets WHERE source = ? AND predict_id = ? AND status IN ('PENDING', 'RESERVED') LIMIT 1",
                (source, int(predict_id)),
            ).fetchone()
            return row is not None

    def update_settlement(
        self,
        predict_id: int,
        status: str,
        actual_gain: float,
        source: Optional[str] = None,
        settled_at: Optional[int] = None,
    ) -> int:
        norm_status = str(status).strip().upper()
        if norm_status not in VALID_SETTLEMENT_STATUSES:
            raise ValueError(
                f"Invalid settlement status {status!r}. Expected one of {VALID_SETTLEMENT_STATUSES}."
            )
        gain_val = _require_finite_float(actual_gain, "actual_gain")
        settle_ts = int(settled_at) if settled_at is not None else int(time.time())

        with self._transaction() as conn:
            conn.row_factory = sqlite3.Row
            if source:
                rows = conn.execute(
                    "SELECT id, coins FROM bets WHERE predict_id = ? AND source = ? AND status != 'RESERVED' ORDER BY id ASC",
                    (int(predict_id), source),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, coins FROM bets WHERE predict_id = ? AND status != 'RESERVED' ORDER BY id ASC",
                    (int(predict_id),),
                ).fetchall()

            if not rows:
                return 0

            total_coins = sum(max(0, int(r["coins"] or 0)) for r in rows)
            n = len(rows)
            target_total = round(gain_val, 4)
            running_sum = 0.0
            for idx, r in enumerate(rows):
                if idx == n - 1:
                    allocated = round(target_total - running_sum, 4)
                else:
                    row_coins = max(0, int(r["coins"] or 0))
                    if total_coins > 0:
                        allocated = round(gain_val * (row_coins / float(total_coins)), 4)
                    else:
                        allocated = round(gain_val / float(n), 4)
                    running_sum += allocated
                conn.execute(
                    "UPDATE bets SET status = ?, actual_gain = ?, settled_at = COALESCE(settled_at, ?) WHERE id = ?",
                    (norm_status, allocated, settle_ts, int(r["id"])),
                )
            return n

    def get_summary(self) -> Dict[str, Any]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT status, coins, actual_gain FROM bets").fetchall()
        won = sum(1 for r in rows if r["status"] == "WON")
        lost = sum(1 for r in rows if r["status"] == "LOST")
        void = sum(1 for r in rows if r["status"] == "VOID")
        pending = sum(1 for r in rows if r["status"] in ACTIVE_EXPOSURE_STATUSES)
        pending_coins = sum(int(r["coins"] or 0) for r in rows if r["status"] in ACTIVE_EXPOSURE_STATUSES)
        realized_pnl = sum(
            _safe_float(r["actual_gain"], 0.0)
            for r in rows
            if r["status"] in VALID_SETTLEMENT_STATUSES
        )
        return {
            "total_bets": len(rows),
            "won": won,
            "lost": lost,
            "void": void,
            "pending": pending,
            "pending_coins": pending_coins,
            "realized_pnl": round(realized_pnl, 2),
        }

    def _compute_analytics_from_rows(self, rows: List[sqlite3.Row]) -> Dict[str, Any]:
        total_bets = len(rows)
        won = 0
        lost = 0
        void = 0
        pending = 0
        pending_coins = 0
        settled_staked = 0
        gross_profit = 0.0
        gross_loss = 0.0
        realized_pnl = 0.0

        cum_pnl = 0.0
        peak_pnl = 0.0
        max_drawdown = 0.0

        brier_terms: List[float] = []
        by_source: Dict[str, Dict[str, Any]] = {}

        for r in rows:
            st = str(r["status"] or "PENDING")
            coins = max(0, int(r["coins"] or 0))
            gain = _safe_float(r["actual_gain"], 0.0)
            p_true = _safe_float(r["true_prob"], 0.0)
            src = str(r["source"] or "unknown")

            src_bucket = by_source.setdefault(
                src, {"bets": 0, "settled": 0, "staked_coins": 0, "realized_pnl": 0.0}
            )
            src_bucket["bets"] += 1
            src_bucket["staked_coins"] += coins

            if st in ACTIVE_EXPOSURE_STATUSES:
                pending += 1
                pending_coins += coins
                continue

            if st == "VOID":
                void += 1
                src_bucket["settled"] += 1
                src_bucket["realized_pnl"] = round(src_bucket["realized_pnl"] + gain, 4)
                realized_pnl += gain
                cum_pnl += gain
                if cum_pnl > peak_pnl:
                    peak_pnl = cum_pnl
                dd = peak_pnl - cum_pnl
                if dd > max_drawdown:
                    max_drawdown = dd
                continue

            if st not in ("WON", "LOST"):
                continue

            src_bucket["settled"] += 1
            src_bucket["realized_pnl"] = round(src_bucket["realized_pnl"] + gain, 4)
            settled_staked += coins
            realized_pnl += gain

            if st == "WON":
                won += 1
            else:
                lost += 1

            if gain >= 0.0:
                gross_profit += gain
            else:
                gross_loss += abs(gain)

            cum_pnl += gain
            if cum_pnl > peak_pnl:
                peak_pnl = cum_pnl
            dd = peak_pnl - cum_pnl
            if dd > max_drawdown:
                max_drawdown = dd

            if 0.0 < p_true <= 1.0:
                outcome = 1.0 if st == "WON" else 0.0
                brier_terms.append((p_true - outcome) ** 2)

        settled_bets = won + lost
        win_rate_pct = (won / float(settled_bets) * 100.0) if settled_bets > 0 else 0.0
        roi_pct = (realized_pnl / float(settled_staked) * 100.0) if settled_staked > 0 else 0.0
        profit_factor: Optional[float] = (
            round(gross_profit / gross_loss, 3) if gross_loss > 0.0 else (None if gross_profit == 0.0 else float("inf"))
        )
        brier_score: Optional[float] = (
            round(sum(brier_terms) / float(len(brier_terms)), 4) if brier_terms else None
        )
        current_drawdown = max(0.0, peak_pnl - cum_pnl)

        return {
            "total_bets": total_bets,
            "settled_bets": settled_bets,
            "won": won,
            "lost": lost,
            "void": void,
            "pending": pending,
            "pending_coins": pending_coins,
            "settled_staked_coins": settled_staked,
            "win_rate_pct": round(win_rate_pct, 2),
            "realized_pnl": round(realized_pnl, 2),
            "roi_pct": round(roi_pct, 2),
            "gross_profit": round(gross_profit, 2),
            "gross_loss": round(gross_loss, 2),
            "profit_factor": profit_factor,
            "max_drawdown_coins": round(max_drawdown, 2),
            "current_drawdown_coins": round(current_drawdown, 2),
            "brier_score": brier_score,
            "calibrated_samples": len(brier_terms),
            "by_source": by_source,
        }

    def get_analytics(self) -> Dict[str, Any]:
        """Computes quantitative portfolio metrics: ROI %, Profit Factor, Drawdown, and Brier Calibration."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM bets ORDER BY created_at ASC, id ASC").fetchall()
        return self._compute_analytics_from_rows(rows)

    def _compute_daily_stats_with_conn(
        self,
        conn: sqlite3.Connection,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = now_ts if (now_ts is not None and math.isfinite(now_ts)) else time.time()
        dt = datetime.datetime.fromtimestamp(ts)
        day_start = int(datetime.datetime(dt.year, dt.month, dt.day, 0, 0, 0).timestamp())
        day_end = day_start + 86400

        conn.row_factory = sqlite3.Row
        created_rows = conn.execute(
            """
            SELECT coins FROM bets
            WHERE created_at >= ? AND created_at < ?
              AND status IN ('PENDING', 'RESERVED', 'WON', 'LOST', 'VOID')
            """,
            (day_start, day_end),
        ).fetchall()
        settled_rows = conn.execute(
            """
            SELECT actual_gain FROM bets
            WHERE status IN ('WON', 'LOST', 'VOID')
              AND COALESCE(settled_at, created_at) >= ?
              AND COALESCE(settled_at, created_at) < ?
            """,
            (day_start, day_end),
        ).fetchall()

        daily_staked_coins = sum(max(0, int(r["coins"] or 0)) for r in created_rows)
        daily_realized_pnl = sum(_safe_float(r["actual_gain"], 0.0) for r in settled_rows)
        daily_loss_coins = max(0.0, -daily_realized_pnl)

        return {
            "day_start": day_start,
            "day_end": day_end,
            "daily_bet_count": len(created_rows),
            "daily_staked_coins": daily_staked_coins,
            "daily_realized_pnl": round(daily_realized_pnl, 2),
            "daily_loss_coins": round(daily_loss_coins, 2),
        }

    def get_daily_stats(self, now_ts: Optional[float] = None) -> Dict[str, Any]:
        """Returns local-day staked coins, realized PnL, and daily loss for stop-loss enforcement."""
        with self._connect() as conn:
            return self._compute_daily_stats_with_conn(conn, now_ts=now_ts)

    def _evaluate_guardrails_with_conn(
        self,
        conn: sqlite3.Connection,
        proposed_coins: int,
        bankroll: float = 0.0,
        max_exposure_pct: float = 0.35,
        max_drawdown_coins: float = 0.0,
        max_daily_loss_coins: float = 0.0,
        max_daily_coins: int = 0,
        source: Optional[str] = None,
        predict_id: Optional[int] = None,
        prevent_duplicate_pending: bool = False,
        idempotency_key: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        reasons: List[str] = []

        if isinstance(proposed_coins, bool) or not isinstance(proposed_coins, int) or proposed_coins <= 0:
            reasons.append(f"Proposed stake must be a positive integer, got {proposed_coins!r}.")
            proposed_coins_safe = 0
        else:
            proposed_coins_safe = proposed_coins

        for name, val in (
            ("bankroll", bankroll),
            ("max_exposure_pct", max_exposure_pct),
            ("max_drawdown_coins", max_drawdown_coins),
            ("max_daily_loss_coins", max_daily_loss_coins),
        ):
            if not math.isfinite(val) or val < 0.0:
                reasons.append(f"Invalid risk parameter {name}={val!r} (must be finite and >= 0).")

        if max_exposure_pct > 1.0:
            reasons.append(f"Invalid max_exposure_pct={max_exposure_pct!r} (must be within [0.0, 1.0]).")
        if max_daily_coins < 0:
            reasons.append(f"Invalid max_daily_coins={max_daily_coins!r} (must be >= 0).")

        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM bets ORDER BY created_at ASC, id ASC").fetchall()
        analytics = self._compute_analytics_from_rows(rows)
        daily = self._compute_daily_stats_with_conn(conn, now_ts=now_ts)

        pending_coins = int(analytics["pending_coins"])
        current_dd = float(analytics["current_drawdown_coins"])
        daily_loss = float(daily["daily_loss_coins"])
        daily_staked = int(daily["daily_staked_coins"])

        norm_key = _normalize_idempotency_key(idempotency_key)
        if norm_key is not None:
            dup_key = conn.execute(
                "SELECT id FROM bets WHERE idempotency_key = ? LIMIT 1",
                (norm_key,),
            ).fetchone()
            if dup_key is not None:
                reasons.append(
                    f"Duplicate idempotency key '{norm_key}' already recorded (bet id={dup_key['id']})."
                )

        if prevent_duplicate_pending and source and predict_id is not None:
            dup_row = conn.execute(
                "SELECT 1 FROM bets WHERE source = ? AND predict_id = ? AND status IN ('PENDING', 'RESERVED') LIMIT 1",
                (source, int(predict_id)),
            ).fetchone()
            if dup_row is not None:
                reasons.append(
                    f"Duplicate PENDING position detected for {source}#{predict_id} (omit --no-duplicate to override)."
                )

        projected_exposure_pct = 0.0
        if math.isfinite(bankroll) and bankroll > 0.0 and proposed_coins_safe > 0:
            # Note: live coin balance already excludes pending_coins deducted by Bilibili, so total bankroll at risk
            # equals (live_balance + pending_coins). Exposure ratio = (pending_coins + proposed_coins) / total_equity.
            total_equity = bankroll + pending_coins
            projected_exposure_pct = (
                (pending_coins + proposed_coins_safe) / float(total_equity) if total_equity > 0 else 1.0
            )
            if proposed_coins_safe > bankroll:
                reasons.append(
                    f"Proposed stake ({proposed_coins_safe} coins) exceeds available balance ({bankroll:.1f} coins)."
                )
            elif (
                math.isfinite(max_exposure_pct)
                and 0.0 < max_exposure_pct <= 1.0
                and projected_exposure_pct > max_exposure_pct + 1e-9
            ):
                reasons.append(
                    f"Projected active exposure {(projected_exposure_pct * 100.0):.1f}% "
                    f"({pending_coins + proposed_coins_safe}/{total_equity:.1f} coins) "
                    f"exceeds cap {(max_exposure_pct * 100.0):.1f}%."
                )

        if math.isfinite(max_drawdown_coins) and max_drawdown_coins > 0.0 and current_dd >= max_drawdown_coins:
            reasons.append(
                f"Drawdown circuit breaker active: current drawdown {current_dd:.1f} coins >= limit {max_drawdown_coins:.1f} coins."
            )

        if math.isfinite(max_daily_loss_coins) and max_daily_loss_coins > 0.0 and daily_loss >= max_daily_loss_coins:
            reasons.append(
                f"Daily stop-loss breaker active: today's realized loss {daily_loss:.1f} coins >= limit {max_daily_loss_coins:.1f} coins."
            )

        if max_daily_coins > 0 and (daily_staked + proposed_coins_safe) > max_daily_coins:
            reasons.append(
                f"Daily stake cap exceeded: today's staked {daily_staked} + proposed {proposed_coins_safe} "
                f"= {daily_staked + proposed_coins_safe} coins > limit {max_daily_coins} coins."
            )

        return {
            "allowed": len(reasons) == 0,
            "reasons": reasons,
            "pending_coins": pending_coins,
            "projected_exposure_pct": round(projected_exposure_pct * 100.0, 2),
            "current_drawdown_coins": current_dd,
            "daily_staked_coins": daily_staked,
            "daily_loss_coins": daily_loss,
        }

    def check_risk_guardrails(
        self,
        proposed_coins: int,
        bankroll: float = 0.0,
        max_exposure_pct: float = 0.35,
        max_drawdown_coins: float = 0.0,
        source: Optional[str] = None,
        predict_id: Optional[int] = None,
        prevent_duplicate_pending: bool = False,
        max_daily_loss_coins: float = 0.0,
        max_daily_coins: int = 0,
        idempotency_key: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Evaluates portfolio risk caps (exposure concentration, drawdown, daily stop-loss, duplicate/idempotency)."""
        with self._connect() as conn:
            return self._evaluate_guardrails_with_conn(
                conn=conn,
                proposed_coins=proposed_coins,
                bankroll=bankroll,
                max_exposure_pct=max_exposure_pct,
                max_drawdown_coins=max_drawdown_coins,
                max_daily_loss_coins=max_daily_loss_coins,
                max_daily_coins=max_daily_coins,
                source=source,
                predict_id=predict_id,
                prevent_duplicate_pending=prevent_duplicate_pending,
                idempotency_key=idempotency_key,
                now_ts=now_ts,
            )

    def reserve_bet_with_guardrails(
        self,
        source: str,
        predict_id: int,
        title: str,
        opt_idx: int,
        opt_desc: str,
        coins: int,
        effective_odds: float = 0.0,
        true_prob: float = 0.0,
        ev_ratio: float = 0.0,
        expected_return: float = 0.0,
        category: str = "",
        reason: str = "",
        bankroll: float = 0.0,
        max_exposure_pct: float = 0.35,
        max_drawdown_coins: float = 0.0,
        max_daily_loss_coins: float = 0.0,
        max_daily_coins: int = 0,
        prevent_duplicate_pending: bool = False,
        idempotency_key: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Atomically checks all risk guardrails and inserts a RESERVED bet row inside a single
        SQLite BEGIN IMMEDIATE transaction to prevent TOCTOU concurrent duplicate bets.
        Call `confirm_reserved_bet` after API success or `cancel_reserved_bet` on API failure.
        """
        eff_odds = _require_finite_float(effective_odds, "effective_odds")
        t_prob = _require_finite_float(true_prob, "true_prob")
        ev = _require_finite_float(ev_ratio, "ev_ratio")
        exp_ret = _require_finite_float(expected_return, "expected_return")
        idem_key = _normalize_idempotency_key(idempotency_key)
        ts = int(now_ts) if (now_ts is not None and math.isfinite(now_ts)) else int(time.time())

        with self._transaction() as conn:
            check = self._evaluate_guardrails_with_conn(
                conn=conn,
                proposed_coins=coins,
                bankroll=bankroll,
                max_exposure_pct=max_exposure_pct,
                max_drawdown_coins=max_drawdown_coins,
                max_daily_loss_coins=max_daily_loss_coins,
                max_daily_coins=max_daily_coins,
                source=source,
                predict_id=predict_id,
                prevent_duplicate_pending=prevent_duplicate_pending,
                idempotency_key=idem_key,
                now_ts=now_ts,
            )
            if not check["allowed"]:
                check["bet_id"] = None
                return check

            cur = conn.execute(
                """
                INSERT INTO bets (
                    created_at, source, predict_id, title, category,
                    opt_idx, opt_desc, coins, effective_odds, true_prob,
                    ev_ratio, expected_return, reason, status, idempotency_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RESERVED', ?)
                """,
                (
                    ts,
                    str(source),
                    int(predict_id),
                    str(title),
                    str(category),
                    int(opt_idx),
                    str(opt_desc),
                    int(coins),
                    eff_odds,
                    t_prob,
                    ev,
                    exp_ret,
                    str(reason),
                    idem_key,
                ),
            )
            check["bet_id"] = int(cur.lastrowid or 0)
            return check

    def confirm_reserved_bet(self, bet_id: int) -> bool:
        """Transitions a RESERVED bet to PENDING after the remote API confirms execution."""
        with self._transaction() as conn:
            cur = conn.execute(
                "UPDATE bets SET status = 'PENDING' WHERE id = ? AND status = 'RESERVED'",
                (int(bet_id),),
            )
            return cur.rowcount > 0

    def cancel_reserved_bet(self, bet_id: int) -> bool:
        """Deletes a RESERVED bet when remote API execution fails so quota & idempotency key are released."""
        with self._transaction() as conn:
            cur = conn.execute(
                "DELETE FROM bets WHERE id = ? AND status = 'RESERVED'",
                (int(bet_id),),
            )
            return cur.rowcount > 0

    def export_records(self, out_path: Path, fmt: str = "auto") -> int:
        """Atomically exports full betting history to CSV or JSON and returns number of exported rows."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = [dict(r) for r in conn.execute("SELECT * FROM bets ORDER BY id ASC").fetchall()]

        out_path.parent.mkdir(parents=True, exist_ok=True)
        resolved_fmt = fmt.lower().strip()
        if resolved_fmt == "auto":
            resolved_fmt = "json" if out_path.suffix.lower() == ".json" else "csv"

        tmp_path = out_path.with_name(f".{out_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            if resolved_fmt == "json":
                tmp_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
            elif resolved_fmt == "csv":
                fieldnames = [
                    "id",
                    "created_at",
                    "source",
                    "predict_id",
                    "title",
                    "category",
                    "opt_idx",
                    "opt_desc",
                    "coins",
                    "effective_odds",
                    "true_prob",
                    "ev_ratio",
                    "expected_return",
                    "reason",
                    "status",
                    "actual_gain",
                    "idempotency_key",
                    "settled_at",
                ]
                with tmp_path.open("w", encoding="utf-8", newline="") as f:
                    writer = csv.DictWriter(f, fieldnames=fieldnames)
                    writer.writeheader()
                    for row in rows:
                        writer.writerow({k: row.get(k, "") for k in fieldnames})
            else:
                raise ValueError(f"Unsupported export format '{fmt}'. Expected 'csv' or 'json'.")
            os.replace(tmp_path, out_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return len(rows)
