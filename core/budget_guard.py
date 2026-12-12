"""Pre-call micro-yuan cost budget & hard-quota circuit breaker (2.1V).

1 Yuan = 1,000,000 micro-yuan.
- Prevents runaway retries when `429 insufficient_quota` or `401/403` hits.
- Persists daily & per-creative cost reservations in SQLite (`workspace/budget_ledger.db`).
"""
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from .config import WORKSPACE_DIR

MICRO = 1_000_000
BUDGET_DB_PATH = WORKSPACE_DIR / "budget_ledger.db"
SHANGHAI_TZ = timezone(timedelta(hours=8))


class HardQuotaCircuitError(RuntimeError):
    """Raised immediately on 429 insufficient_quota / 401 / 403 so callers do 0 wasteful retries."""


def today_shanghai() -> str:
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")


def estimate_micro_yuan(input_tokens: int, output_tokens: int, billed_characters: int) -> int:
    """Beijing public pay-as-you-go reference rates: Qwen3.8-Flash ¥0.8/¥2.7 per 1M tokens, Qwen3-TTS ¥1.4/10k chars."""
    return (8 * max(0, input_tokens) + 9) // 10 + (27 * max(0, output_tokens) + 9) // 10 + 140 * max(0, billed_characters)


def classify_api_error(exc: Exception) -> str:
    msg = str(exc).lower()
    if "insufficient_quota" in msg or "quota has been exhausted" in msg or "arrearage" in msg or "overdue" in msg:
        return "OPEN_QUOTA_CIRCUIT"
    if "401" in msg or "403" in msg or "invalid_api_key" in msg or "unauthorized" in msg:
        return "PAUSE_CREDENTIAL"
    if "429" in msg or "rate_limit" in msg or "throttling" in msg:
        return "REQUEUE_WITH_BACKOFF"
    return "TRANSIENT"


class BudgetGuard:
    def __init__(self, db_path: Path = BUDGET_DB_PATH) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._circuit_open_until: float = 0.0
        self._circuit_reason: str = ""
        self._init_db()

    def _init_db(self) -> None:
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS charges(
                    request_id TEXT PRIMARY KEY NOT NULL,
                    creative TEXT NOT NULL,
                    day TEXT NOT NULL,
                    stage TEXT NOT NULL DEFAULT 'ai',
                    reserved INTEGER NOT NULL CHECK(reserved > 0),
                    actual INTEGER CHECK(actual >= 0)
                );
                CREATE INDEX IF NOT EXISTS by_day ON charges(day);
                CREATE INDEX IF NOT EXISTS by_creative ON charges(creative);
                """
            )

    def trip_circuit(self, reason: str, cooldown_sec: float = 300.0) -> None:
        with self._lock:
            self._circuit_open_until = time.time() + cooldown_sec
            self._circuit_reason = reason

    def reset_circuit(self) -> None:
        with self._lock:
            self._circuit_open_until = 0.0
            self._circuit_reason = ""

    def check_circuit(self) -> Optional[str]:
        with self._lock:
            if time.time() < self._circuit_open_until:
                return self._circuit_reason
            return None

    def reserve(
        self,
        request_id: str,
        creative: str,
        upper_micro: int,
        stage: str = "ai",
        daily_yuan: float = 60.0,
        per_creative_yuan: float = 0.30,
    ) -> str:
        circuit_msg = self.check_circuit()
        if circuit_msg:
            raise HardQuotaCircuitError(f"熔断保护生效中（已停止重复扣费请求）：{circuit_msg}")

        day = today_shanghai()
        daily_cap = max(MICRO, int(round(daily_yuan * MICRO)))
        # Hard ceiling: single creative never allowed >= ¥1.00
        creative_cap = min(MICRO - 1, max(50_000, int(round(per_creative_yuan * MICRO))))
        upper = max(1, int(upper_micro))

        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM charges WHERE request_id=?", (request_id,)).fetchone():
                return "DUPLICATE"
            used = db.execute(
                "SELECT COALESCE(SUM(COALESCE(actual, reserved)), 0) FROM charges WHERE creative=?",
                (creative,),
            ).fetchone()[0]
            today_used = db.execute(
                "SELECT COALESCE(SUM(COALESCE(actual, reserved)), 0) FROM charges WHERE day=?",
                (day,),
            ).fetchone()[0]
            if used + upper > creative_cap:
                return "CREATIVE_LIMIT"
            if today_used + upper > daily_cap:
                return "DAILY_LIMIT"
            db.execute(
                "INSERT INTO charges(request_id, creative, day, stage, reserved, actual) VALUES(?,?,?,?,?,NULL)",
                (request_id, creative, day, stage, upper),
            )
            return "RESERVED"

    def settle(self, request_id: str, actual_micro: int) -> str:
        actual = max(0, int(actual_micro))
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT reserved, actual FROM charges WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                return "MISSING"
            db.execute("UPDATE charges SET actual=? WHERE request_id=?", (actual, request_id))
            return "OVERRUN" if actual > row[0] else "SETTLED"

    def get_today_summary(self) -> Dict[str, Any]:
        day = today_shanghai()
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(COALESCE(actual, reserved)), 0) FROM charges WHERE day=?",
                (day,),
            ).fetchone()
        cnt = int(row[0] or 0)
        micro = int(row[1] or 0)
        return {
            "day": day,
            "requests": cnt,
            "spent_yuan": round(micro / MICRO, 4),
            "circuit_open": self.check_circuit() is not None,
            "circuit_reason": self.check_circuit() or "",
        }


budget_guard = BudgetGuard()
