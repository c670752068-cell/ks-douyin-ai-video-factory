"""SQLite persistent publish deduplication & state-machine ledger (2.1V).

Fixes F05 (`results[-120:]` truncation bug) and prevents duplicate uploads to the same account
across restarts, filename renames, or interrupted submissions.
States: READY -> LEASED -> SUBMITTING -> ACCEPTED / PUBLISHED / WAIT_HUMAN / REVIEW / UNKNOWN.
"""
import hashlib
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Any, Dict, List, Optional

from .config import WORKSPACE_DIR

LEDGER_DB_PATH = WORKSPACE_DIR / "publish_ledger.db"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class PublishLedger:
    def __init__(self, db_path: Path = LEDGER_DB_PATH) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as db:
            db.executescript(
                """
                PRAGMA synchronous=FULL;
                CREATE TABLE IF NOT EXISTS publish_jobs(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    uid TEXT NOT NULL,
                    creative_id TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    output_path TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    full_caption TEXT NOT NULL DEFAULT '',
                    product_kw TEXT NOT NULL DEFAULT '',
                    token TEXT,
                    expires REAL,
                    remote_id TEXT,
                    reason TEXT,
                    intent_at REAL,
                    updated_at REAL NOT NULL,
                    state TEXT NOT NULL DEFAULT 'READY' CHECK(state IN (
                        'READY','LEASED','SUBMITTING','UNKNOWN','WAIT_HUMAN','ACCEPTED','PUBLISHED','REVIEW'
                    )),
                    UNIQUE(platform, uid, creative_id),
                    UNIQUE(platform, uid, sha256)
                );
                CREATE INDEX IF NOT EXISTS idx_pub_todo ON publish_jobs(platform, uid, state, id);
                """
            )
        self.recover()

    def recover(self) -> None:
        """Expires stale leases: LEASED -> READY (safe to retry); SUBMITTING -> UNKNOWN (manual reconcile only)."""
        now = time.time()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    """UPDATE publish_jobs
                       SET token=NULL, expires=NULL, updated_at=?,
                           state=CASE state WHEN 'LEASED' THEN 'READY' ELSE 'UNKNOWN' END
                       WHERE state IN ('LEASED', 'SUBMITTING') AND expires <= ?""",
                    (now, now),
                )
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def enqueue_if_new(
        self,
        platform: str,
        uid: str,
        output_path: str | Path,
        title: str = "",
        full_caption: str = "",
        product_kw: str = "",
        creative_id: Optional[str] = None,
    ) -> Optional[int]:
        p = Path(output_path)
        if not p.is_file():
            return None
        digest = sha256_file(p)
        cid = (creative_id or digest[:16]).strip()
        now = time.time()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cur = db.execute(
                    """INSERT INTO publish_jobs
                       (platform, uid, creative_id, sha256, output_path, filename, title, full_caption, product_kw, updated_at, state)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'READY')
                       ON CONFLICT DO NOTHING""",
                    (platform, uid, cid, digest, str(p.resolve()), p.name, title, full_caption, product_kw, now),
                )
                db.commit()
                return cur.lastrowid if cur.rowcount else None
            except BaseException:
                db.rollback()
                raise

    def has_unknown_lock(self, platform: str, uid: str) -> bool:
        self.recover()
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT 1 FROM publish_jobs WHERE platform=? AND uid=? AND state='UNKNOWN' LIMIT 1",
                (platform, uid),
            ).fetchone()
            return row is not None

    def claim_batch(
        self,
        platform: str,
        uid: str,
        limit: int = 20,
        ttl: int = 600,
        accept: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> List[Dict[str, Any]]:
        """Atomically leases up to `limit` READY jobs for `(platform, uid)` in insertion order.

        `accept` (optional) filters rows, e.g. by niche; rejected rows stay READY untouched."""
        self.recover()
        now = time.time()
        cap = limit if limit > 0 else 10_000
        claimed: List[Dict[str, Any]] = []
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                rows = db.execute(
                    """SELECT * FROM publish_jobs
                       WHERE platform=? AND uid=? AND state='READY'
                       ORDER BY id ASC LIMIT ?""",
                    (platform, uid, 100_000 if accept else cap),
                ).fetchall()
                if accept is not None:
                    rows = [r for r in rows if accept(dict(r))][:cap]
                for r in rows:
                    tok = secrets.token_hex(16)
                    db.execute(
                        "UPDATE publish_jobs SET state='LEASED', token=?, expires=?, updated_at=? WHERE id=?",
                        (tok, now + ttl, now, r["id"]),
                    )
                    d = dict(r)
                    d["token"] = tok
                    claimed.append(d)
                db.commit()
            except BaseException:
                db.rollback()
                raise
        return claimed

    def mark_submitting(self, job_id: int, token: str) -> bool:
        now = time.time()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cur = db.execute(
                    """UPDATE publish_jobs SET state='SUBMITTING', intent_at=?, updated_at=?
                       WHERE id=? AND token=? AND state='LEASED'""",
                    (now, now, job_id, token),
                )
                db.commit()
                return cur.rowcount > 0
            except BaseException:
                db.rollback()
                raise

    def mark_state(self, job_id: int, state: str, reason: str = "", remote_id: Optional[str] = None) -> None:
        now = time.time()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    """UPDATE publish_jobs
                       SET state=?, reason=?, remote_id=COALESCE(?, remote_id),
                           token=NULL, expires=NULL, updated_at=?
                       WHERE id=?""",
                    (state, reason[:300], remote_id, now, job_id),
                )
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def release_unstarted(self, jobs: List[Dict[str, Any]]) -> None:
        """Returns untouched LEASED jobs back to READY when user clicks Stop mid-batch."""
        now = time.time()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                for j in jobs:
                    db.execute(
                        """UPDATE publish_jobs SET state='READY', token=NULL, expires=NULL, updated_at=?
                           WHERE id=? AND token=? AND state='LEASED'""",
                        (now, j["id"], j["token"]),
                    )
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def get_counts(self, platform: str, uid: str) -> Dict[str, int]:
        self.recover()
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT state, COUNT(*) AS cnt FROM publish_jobs WHERE platform=? AND uid=? GROUP BY state",
                (platform, uid),
            ).fetchall()
            return {r["state"]: int(r["cnt"]) for r in rows}

    def list_jobs(self, platform: str, uid: str, limit: int = 200) -> List[Dict[str, Any]]:
        self.recover()
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT id, platform, uid, creative_id, filename, output_path, title, product_kw,
                          remote_id, reason, state, updated_at
                   FROM publish_jobs
                   WHERE platform=? AND uid=?
                   ORDER BY id DESC LIMIT ?""",
                (platform, uid, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def reset_job_to_ready(self, job_id: int) -> bool:
        now = time.time()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cur = db.execute(
                    """UPDATE publish_jobs
                       SET state='READY', reason='人工复核放行', token=NULL, expires=NULL, updated_at=?
                       WHERE id=? AND state IN ('REVIEW','UNKNOWN','WAIT_HUMAN')""",
                    (now, job_id),
                )
                db.commit()
                return cur.rowcount > 0
            except BaseException:
                db.rollback()
                raise

    def reset_all_review(self, platform: str, uid: str) -> int:
        """Requeues every REVIEW job of one account (UNKNOWN is never touched: it may already be published)."""
        now = time.time()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cur = db.execute(
                    """UPDATE publish_jobs
                       SET state='READY', reason='复核任务一键重新排队', token=NULL, expires=NULL, updated_at=?
                       WHERE platform=? AND uid=? AND state='REVIEW'""",
                    (now, platform, uid),
                )
                db.commit()
                return cur.rowcount
            except BaseException:
                db.rollback()
                raise

    def mark_job_done_manual(self, job_id: int) -> bool:
        now = time.time()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cur = db.execute(
                    """UPDATE publish_jobs
                       SET state='PUBLISHED', reason='人工核对已发布', token=NULL, expires=NULL, updated_at=?
                       WHERE id=?""",
                    (now, job_id),
                )
                db.commit()
                return cur.rowcount > 0
            except BaseException:
                db.rollback()
                raise

    def clear_non_published(self, platform: str, uid: str) -> int:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cur = db.execute(
                    "DELETE FROM publish_jobs WHERE platform=? AND uid=? AND state NOT IN ('ACCEPTED','PUBLISHED')",
                    (platform, uid),
                )
                db.commit()
                return cur.rowcount
            except BaseException:
                db.rollback()
                raise

    def rename_uid(self, platform: str, old_uid: str, new_uid: str) -> None:
        if not old_uid or not new_uid or old_uid == new_uid:
            return
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "UPDATE OR IGNORE publish_jobs SET uid=? WHERE platform=? AND uid=?",
                    (new_uid, platform, old_uid),
                )
                db.commit()
            except BaseException:
                db.rollback()
                raise


publish_ledger = PublishLedger()
